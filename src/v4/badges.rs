use super::{
    Pagination, Project, VISIBLE_PROJECTS, bad_request, find_from_connection, groups, input::Input,
    issues, lifecycle, viewer,
};
use crate::{
    App,
    access::{Permission, WebResult, authenticated_v4, internal, lock_token, missing},
    push_access::lock_membership,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

mod render;

#[derive(Clone, Copy)]
enum Kind {
    Project,
    Group,
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/badges",
            get(list).post(create).layer(Extension(Kind::Project)),
        )
        .route(
            "/projects/{id}/badges/render",
            get(preview).layer(Extension(Kind::Project)),
        )
        .route(
            "/projects/{id}/badges/{badge}",
            get(detail)
                .put(update)
                .delete(remove)
                .layer(Extension(Kind::Project)),
        )
        .route(
            "/groups/{group}/badges",
            get(list).post(create).layer(Extension(Kind::Group)),
        )
        .route(
            "/groups/{group}/badges/render",
            get(preview).layer(Extension(Kind::Group)),
        )
        .route(
            "/groups/{group}/badges/{badge}",
            get(detail)
                .put(update)
                .delete(remove)
                .layer(Extension(Kind::Group)),
        )
}

struct Source {
    project: Option<Uuid>,
    group: Option<i64>,
    sample: Option<Project>,
    actor: String,
}

#[derive(Clone, Copy, PartialEq)]
enum Access {
    Read,
    Preview,
    Write,
}

async fn authorize(
    app: &App,
    headers: &HeaderMap,
    kind: Kind,
    id: &str,
    access: Access,
) -> WebResult<(Source, Transaction<'static, Postgres>)> {
    let (actor, token) = if access == Access::Read {
        (viewer(app, headers).await?, None)
    } else {
        let (actor, token) = authenticated_v4(&app.db, headers).await?;
        (actor, Some(token))
    };
    let mut tx = if access == Access::Write {
        let mut tx = app.db.begin().await.map_err(internal)?;
        groups::lock_shared(&mut tx).await?;
        tx
    } else {
        issues::snapshot(&app.db).await?
    };
    let (project, group, sample) = match kind {
        Kind::Project => {
            let p = find_from_connection(&mut *tx, &actor, id, VISIBLE_PROJECTS).await?;
            if access != Access::Read {
                let role = Permission::from_role(&p.role)?;
                if role < Permission::Maintain {
                    return Err(issues::forbidden());
                }
                if access == Access::Write {
                    if lock_membership(&mut tx, p.id, &actor, role).await? < Permission::Maintain {
                        return Err(issues::forbidden());
                    }
                    lifecycle::writable(&mut tx, p.id).await?;
                }
            }
            (Some(p.id), None, Some(p))
        }
        Kind::Group => {
            let group = groups::planning(&mut tx, &actor, id).await?;
            if (access != Access::Read && group.access_level < 50)
                || (access == Access::Write && (group.archived || group.pending_deletion))
            {
                return Err(issues::forbidden());
            }
            // CE previews group badges against a project visible to the requesting user.
            let sample=sqlx::query_as::<_,Project>(&format!(
                "SELECT {} {VISIBLE_PROJECTS} WHERE p.actor=$1 AND p.namespace_id=$2 ORDER BY p.api_id LIMIT 1",super::PROJECT_FIELDS))
                .bind(&actor).bind(group.id).fetch_optional(&mut *tx).await.map_err(internal)?;
            (None, Some(group.id), sample)
        }
    };
    if let Some(token) = token
        && access == Access::Write
    {
        lock_token(&mut tx, &actor, &token).await?;
    }
    Ok((
        Source {
            project,
            group,
            sample,
            actor,
        },
        tx,
    ))
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    pagination: Pagination,
    name: Option<String>,
}

#[derive(Deserialize)]
struct Fields {
    link_url: Option<String>,
    image_url: Option<String>,
    name: Option<String>,
}

#[derive(sqlx::FromRow)]
struct Badge {
    id: i64,
    group_id: Option<i64>,
    name: Option<String>,
    link_url: String,
    image_url: String,
}

impl Fields {
    fn validate(&self) -> WebResult<()> {
        if self
            .name
            .as_ref()
            .is_some_and(|s| s.chars().count() > 255 || s.contains('\0'))
        {
            return Err(bad_request("Invalid badge name"));
        }
        for address in [&self.link_url, &self.image_url].into_iter().flatten() {
            if address.len() > 8192
                || address.chars().any(char::is_control)
                || !url::Url::parse(
                    &address
                        .replace("%{gitlab_server}", "gitlab.example.org")
                        .replace("%{gitlab_pages_domain}", "pages.example.org"),
                )
                .is_ok_and(|url| {
                    matches!(url.scheme(), "http" | "https")
                        && url.has_host()
                        && url.username().is_empty()
                        && url.password().is_none()
                })
            {
                return Err(bad_request("Invalid badge URL"));
            }
        }
        Ok(())
    }
    fn new_badge(self, group_id: Option<i64>) -> WebResult<Badge> {
        self.validate()?;
        Ok(Badge {
            id: 0,
            group_id,
            name: self.name,
            link_url: self
                .link_url
                .ok_or_else(|| bad_request("Missing link_url"))?,
            image_url: self
                .image_url
                .ok_or_else(|| bad_request("Missing image_url"))?,
        })
    }
}

async fn list(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(filter): Query<Filter>,
) -> WebResult<Response> {
    let page = filter.pagination.validate()?;
    let (source, mut tx) = authorize(&app, &headers, kind, &id, Access::Read).await?;
    // Only lists include inherited group badges. Individual operations always
    // require the owning group or project, even for a maintainer of both.
    let scope =
        "FROM badges WHERE (project_id=(SELECT p.api_id FROM forge_projects p WHERE p.id=$1)
        OR ($1 IS NULL AND group_id=$2) OR group_id IN (
            SELECT unnest(n.traversal_ids) FROM forge_projects p
            JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$1
        )) AND ($3::text IS NULL OR name=$3)";
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {scope}"))
        .bind(source.project)
        .bind(source.group)
        .bind(&filter.name)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows =
        sqlx::query_as::<_, Badge>(&format!("SELECT * {scope} ORDER BY id LIMIT $4 OFFSET $5"))
            .bind(source.project)
            .bind(source.group)
            .bind(filter.name)
            .bind(i64::from(page.size))
            .bind(page.offset() as i64)
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let render = render::Context::load(&app, source, &rows).await;
    let values = rows.into_iter().map(|b| render.entity(b)).collect();
    page.response(&app.origin, &uri, values, total as u64)
}

async fn result(app: &App, source: Source, badge: Badge) -> WebResult<Json<Value>> {
    let render = render::Context::load(app, source, std::slice::from_ref(&badge)).await;
    Ok(Json(render.entity(badge)))
}

async fn preview(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Query(fields): Query<Fields>,
) -> WebResult<Json<Value>> {
    let (source, tx) = authorize(&app, &headers, kind, &id, Access::Preview).await?;
    tx.commit().await.map_err(internal)?;
    let badge = fields.new_badge(source.group)?;
    result(&app, source, badge).await
}

const OWNER: &str = "id=$1 AND (project_id=(SELECT p.api_id FROM forge_projects p WHERE p.id=$2)
    OR ($2 IS NULL AND group_id=$3))";

async fn detail(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path((id, badge)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let (source, mut tx) = authorize(&app, &headers, kind, &id, Access::Read).await?;
    let row = sqlx::query_as(&format!("SELECT * FROM badges WHERE {OWNER}"))
        .bind(badge)
        .bind(source.project)
        .bind(source.group)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    result(&app, source, row).await
}

async fn create(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Input(fields): Input<Fields>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let (source, mut tx) = authorize(&app, &headers, kind, &id, Access::Write).await?;
    let mut row = fields.new_badge(source.group)?;
    row.id = sqlx::query_scalar(
        "INSERT INTO badges(project_id,group_id,name,link_url,image_url)
         SELECT p.api_id,$2,$3,$4,$5 FROM (VALUES ($1::uuid)) target(id)
         LEFT JOIN forge_projects p ON p.id=target.id
         WHERE target.id IS NULL OR p.id IS NOT NULL RETURNING id",
    )
    .bind(source.project)
    .bind(source.group)
    .bind(&row.name)
    .bind(&row.link_url)
    .bind(&row.image_url)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, result(&app, source, row).await?))
}

async fn update(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path((id, badge)): Path<(String, i64)>,
    headers: HeaderMap,
    Input(fields): Input<Fields>,
) -> WebResult<Json<Value>> {
    let (source, mut tx) = authorize(&app, &headers, kind, &id, Access::Write).await?;
    fields.validate()?;
    let row = sqlx::query_as(&format!(
        "UPDATE badges SET name=coalesce($4,name),link_url=coalesce($5,link_url),image_url=coalesce($6,image_url)
         WHERE {OWNER} RETURNING *"
    ))
        .bind(badge).bind(source.project).bind(source.group)
        .bind(fields.name).bind(fields.link_url).bind(fields.image_url)
        .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    result(&app, source, row).await
}

async fn remove(
    State(app): State<App>,
    Extension(kind): Extension<Kind>,
    Path((id, badge)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (source, mut tx) = authorize(&app, &headers, kind, &id, Access::Write).await?;
    let removed = sqlx::query(&format!("DELETE FROM badges WHERE {OWNER}"))
        .bind(badge)
        .bind(source.project)
        .bind(source.group)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if removed.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
