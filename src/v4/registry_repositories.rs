pub(super) mod cleanup;
mod provider;
pub(crate) mod rules;
pub(crate) mod web;

use super::{
    Pagination, Project, VISIBLE_PROJECTS, find_from_connection,
    issues::{forbidden, snapshot},
    viewer,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
};
use axum::{
    Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Uri, header},
    response::Response,
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(rules::routes())
        .route("/projects/{id}/registry/repositories", get(list))
        .route(
            "/projects/{id}/registry/repositories/{repository_id}/tags",
            get(tags).delete(cleanup::bulk),
        )
        .route(
            "/projects/{id}/registry/repositories/{repository_id}/tags/{tag}",
            get(tag).delete(cleanup::one),
        )
        .route(
            "/projects/{id}/registry/repositories/{repository_id}",
            axum::routing::delete(cleanup::repository),
        )
}

#[derive(sqlx::FromRow)]
struct RegistryRepository {
    id: i64,
    name: String,
    created_at: DateTime<Utc>,
}

async fn visible_project(tx: &mut sqlx::PgConnection, actor: &str, id: &str) -> WebResult<Project> {
    let project = find_from_connection(&mut *tx, actor, id, VISIBLE_PROJECTS).await?;
    let (active, level): (bool, super::ci_visibility::Level) =
        sqlx::query_as("SELECT deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id),container_registry_access_level FROM forge_projects WHERE id=$1")
            .bind(project.id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    if !active {
        return Err(missing());
    }
    let member = project.direct_level.max(project.group_level);
    if project.visibility == "private" && member.is_none() {
        return Err(missing());
    }
    let reader = member.is_some_and(|level| level >= 20);
    use super::ci_visibility::Level;
    if level == Level::Disabled
        || ((level == Level::Private || project.visibility == "private") && !reader)
    {
        return Err(forbidden());
    }
    Ok(project)
}

fn repository_path(project: &Project, name: &str) -> String {
    if name.is_empty() {
        format!("{}/{}", project.owner, project.name)
    } else {
        format!("{}/{}/{name}", project.owner, project.name)
    }
}

fn public_host(app: &App) -> Option<&str> {
    app.registry_public_url
        .as_ref()
        .map(|registry| &registry[url::Position::BeforeHost..url::Position::AfterPort])
}

async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    if app.registry_signer.is_none() {
        return Err(missing());
    }
    let actor = viewer(&app, &headers).await?;
    let page = pagination.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let project = visible_project(&mut tx, &actor, &id).await?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM container_registry_repositories WHERE project_id=$1",
    )
    .bind(project.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let records: Vec<RegistryRepository> = sqlx::query_as(
        "SELECT id,name,created_at FROM container_registry_repositories
         WHERE project_id=$1 ORDER BY id LIMIT $2 OFFSET $3",
    )
    .bind(project.id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;

    let host = public_host(&app);
    let items = records
        .into_iter()
        .map(|record| {
            let path = repository_path(&project, &record.name);
            json!({
                "id": record.id,
                "name": record.name,
                "path": path,
                "project_id": project.api_id,
                "location": host.map(|host| format!("{host}/{path}")),
                "created_at": record.created_at,
                "cleanup_policy_started_at": Value::Null,
                "status": Value::Null,
            })
        })
        .collect();
    page.response(&app.origin, &uri, items, total as u64)
}

#[derive(Deserialize)]
struct TagQuery {
    #[serde(flatten)]
    page: Pagination,
    pagination: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
    last: Option<String>,
}

async fn tags(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, repository_id)): Path<(String, i64)>,
    Query(query): Query<TagQuery>,
) -> WebResult<Response> {
    if app.registry_signer.is_none() {
        return Err(missing());
    }
    let actor = viewer(&app, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let project = visible_project(&mut tx, &actor, &id).await?;
    let name: String = sqlx::query_scalar(
        "SELECT name FROM container_registry_repositories WHERE id=$1 AND project_id=$2",
    )
    .bind(repository_id)
    .bind(project.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;

    let page = query.page.validate()?;
    let order = query.order_by.as_deref().unwrap_or("name");
    let sort = query.sort.as_deref().unwrap_or("asc");
    let provider_sort = match query.pagination.as_deref() {
        Some("keyset") => {
            if !matches!(order, "name" | "published_at") {
                return Err(super::bad_request(
                    "order_by must be one of: name, published_at",
                ));
            }
            if !matches!(sort, "asc" | "desc") {
                return Err(super::bad_request("sort must be one of: asc, desc"));
            }
            if query
                .last
                .as_deref()
                .is_some_and(|last| !last.is_empty() && !provider::valid_cursor(last))
            {
                return Err(super::bad_request("Invalid registry tag cursor"));
            }
            Some(if sort == "desc" {
                format!("-{order}")
            } else {
                order.to_owned()
            })
        }
        _ => {
            if order == "published_at" {
                return Err(super::bad_request(
                    "order_by published_at requires keyset pagination",
                ));
            }
            None
        }
    };

    let origin = app
        .registry_api_url
        .as_ref()
        .ok_or_else(provider::unavailable)?;
    let repository = repository_path(&project, &name);
    let token =
        crate::container_registry::repository_pull_token(&app, &actor, &repository, project.id)
            .await?;
    let mode = if let Some(sort) = &provider_sort {
        provider::Mode::Keyset {
            size: page.size,
            sort,
            cursor: query.last.as_deref().filter(|last| !last.is_empty()),
        }
    } else {
        provider::Mode::Offset
    };
    let provider::Tags { entries, next, .. } =
        provider::tags(origin, &repository, &token, mode).await?;
    let mut names: Vec<_> = entries.into_iter().map(|tag| tag.name).collect();
    let host = public_host(&app);
    let entry = |name| {
        let path = format!("{repository}:{name}");
        json!({"name":name,"path":path,"location":host.map(|host| format!("{host}/{path}"))})
    };

    if provider_sort.is_some() {
        let mut response =
            super::json::response(&names.into_iter().map(entry).collect::<Vec<_>>())?;
        if let Some(next) = next {
            let link = continuation(&app.origin, &uri, &next);
            response
                .headers_mut()
                .insert(header::LINK, link.parse().map_err(internal)?);
        }
        return Ok(response);
    }

    names.sort_unstable();
    if names.windows(2).any(|pair| pair[0] == pair[1]) {
        return Err(provider::unavailable());
    }
    let total = names.len() as u64;
    let items = page.slice(names).into_iter().map(entry).collect();
    let safe_query = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(tag_link_parameters(&uri))
        .finish();
    let safe_uri: Uri = format!("{}?{safe_query}", uri.path())
        .parse()
        .map_err(internal)?;
    let pages = total.div_ceil(u64::from(page.size)).max(1);
    let current = u64::from(page.number);
    let prev = (current > 1 && current <= pages).then_some(current - 1);
    page.response_with_navigation(&app.origin, &safe_uri, items, total, pages, prev)
}

fn continuation(origin: &url::Url, uri: &Uri, cursor: &str) -> String {
    let mut link = origin.clone();
    link.set_path(uri.path());
    link.query_pairs_mut()
        .extend_pairs(tag_link_parameters(uri))
        .append_pair("last", cursor);
    format!("<{link}>; rel=\"next\"")
}

fn tag_link_parameters(
    uri: &Uri,
) -> impl Iterator<Item = (std::borrow::Cow<'_, str>, std::borrow::Cow<'_, str>)> {
    url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).filter(|(key, _)| {
        matches!(
            key.as_ref(),
            "page" | "per_page" | "pagination" | "order_by" | "sort"
        )
    })
}

async fn tag(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, repository_id, tag)): Path<(String, i64, String)>,
) -> WebResult<axum::Json<Value>> {
    if !provider::valid_tag(&tag) {
        return Err(missing());
    }
    let actor = viewer(&app, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let project = visible_project(&mut tx, &actor, &id).await?;
    let name = cleanup::repository_name(&mut tx, project.id, repository_id).await?;
    tx.commit().await.map_err(internal)?;
    let repository = repository_path(&project, &name);
    let origin = app
        .registry_api_url
        .as_ref()
        .ok_or_else(provider::unavailable)?;
    let token =
        crate::container_registry::repository_pull_token(&app, &actor, &repository, project.id)
            .await?;
    let entry = provider::tag(origin, &repository, &token, &tag)
        .await?
        .ok_or_else(missing)?;
    let path = format!("{repository}:{tag}");
    Ok(axum::Json(json!({
        "name": tag, "path":path,"location":public_host(&app).map(|host| format!("{host}/{path}")),
        "digest":entry.digest,"created_at":entry.created_at,"published_at":entry.published_at,
    })))
}
