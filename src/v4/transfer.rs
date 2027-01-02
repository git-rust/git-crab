use super::{
    PROJECT_FIELDS, PROJECT_FROM, Pagination, Project, READABLE_PROJECTS, VISIBLE_PROJECTS,
    bad_request, find_from, groups, issues, viewer,
};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal, missing, valid_name},
};
use axum::{
    Json,
    extract::{MatchedPath, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    middleware::Next,
    response::{IntoResponse, Response},
};
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use serde_json::Value;
use std::{borrow::Cow, collections::BTreeMap};
use uuid::Uuid;

const ALLOWED: &str = "n.kind='user' OR a.access_level>=CASE n.project_creation_level
            WHEN 'owner' THEN 50 WHEN 'noone' THEN 51 ELSE 40 END";

pub(crate) async fn redirect_browser_alias(
    State(app): State<App>,
    request: Request,
    next: Next,
) -> Response {
    let method = request.method();
    let uri = request.uri();
    let headers = request.headers();
    let home = request
        .extensions()
        .get::<MatchedPath>()
        .is_some_and(|path| path.as_str() == "/{owner}/{project}");
    let response: WebResult<Option<Response>> = async {
        if !matches!(*method, Method::GET | Method::HEAD) {
            return Ok(None);
        }
        let mut segments = uri.path().trim_start_matches('/').splitn(3, '/');
        let (Some(owner), Some(name)) = (segments.next(), segments.next()) else {
            return Ok(None);
        };
        let suffix = segments.next();
        let scope = match suffix {
            Some(path) if path.starts_with("-/") || path == "edit" => READABLE_PROJECTS,
            None if home => VISIBLE_PROJECTS,
            _ => return Ok(None),
        };
        let Ok(owner) = percent_decode_str(owner).decode_utf8() else {
            return Ok(None);
        };
        if !crate::namespaces::valid_path(&owner) || !valid_name(name) {
            return Ok(None);
        }
        let requested = format!("{owner}/{name}");
        let alias: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_redirects WHERE full_path=$1)")
                .bind(&requested)
                .fetch_one(&app.db)
                .await
                .map_err(internal)?;
        if !alias {
            return Ok(None);
        }
        let Ok(actor) = viewer(&app, headers).await else {
            return Ok(None);
        };
        let Ok(project) = find_from(&app, &actor, &requested, scope).await else {
            return Ok(None);
        };
        if *method == Method::HEAD {
            return Ok(Some(missing().into_response()));
        }
        let mut location = format!("/{}/{}", project.owner, project.name);
        if let Some(suffix) = suffix {
            location.push('/');
            location.push_str(suffix);
        }
        if let Some(query) = uri.query() {
            location.push('?');
            location.push_str(&browser_alias_query(suffix, query));
        }
        Ok(Some(moved(location)))
    }
    .await;
    match response {
        Ok(Some(response)) => response,
        Ok(None) => next.run(request).await,
        Err(error) => error.into_response(),
    }
}

fn browser_alias_query<'a>(suffix: Option<&str>, query: &'a str) -> Cow<'a, str> {
    // Archive and other data routes can include credentials or structured query values.
    if suffix.is_some_and(|path| !path.starts_with("-/tree/")) {
        return Cow::Borrowed(query);
    }
    let mut fields = BTreeMap::new();
    for (name, value) in url::form_urlencoded::parse(query.as_bytes()) {
        let lower = name.to_ascii_lowercase();
        if name.is_empty()
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
            || [
                "auth",
                "credential",
                "expires",
                "signature",
                "token",
                "x-amz",
                "x-goog",
            ]
            .iter()
            .any(|signed| lower.contains(*signed))
        {
            return Cow::Borrowed(query);
        }
        fields.insert(name, value);
    }
    Cow::Owned(
        url::form_urlencoded::Serializer::new(String::new())
            .extend_pairs(fields)
            .finish(),
    )
}

pub(super) fn moved(location: String) -> Response {
    (
        StatusCode::MOVED_PERMANENTLY,
        [
            (header::LOCATION, location),
            (header::CACHE_CONTROL, "no-store".into()),
        ],
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::browser_alias_query;

    #[test]
    fn normalizes_scalar_navigation_and_preserves_structured_and_download_queries() {
        let query = "ref_type=heads&fixture=%2B%23&fixture=x%2Fy";
        assert_eq!(
            browser_alias_query(Some("-/tree/main"), query),
            "fixture=x%2Fy&ref_type=heads"
        );
        assert_eq!(
            browser_alias_query(Some("-/archive/main/project.tar.gz"), query),
            query
        );
        for raw in [
            "scopes%5B%5D=a&scopes%5B%5D=b",
            "X-Amz-Signature=a%2Bb&scope=b",
        ] {
            assert_eq!(browser_alias_query(None, raw), raw);
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum NamespaceRef {
    Id(i64),
    Path(String),
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Input {
    namespace: NamespaceRef,
}
#[derive(Deserialize)]
pub(super) struct Params {
    pub(super) namespace: Option<String>,
}

pub(super) async fn transfer(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Query(params): Query<Params>,
    body: Option<Json<Input>>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let target = match (params.namespace, body) {
        (Some(path), None) => path,
        (
            None,
            Some(Json(Input {
                namespace: NamespaceRef::Path(path),
            })),
        ) => path,
        (
            None,
            Some(Json(Input {
                namespace: NamespaceRef::Id(number),
            })),
        ) => number.to_string(),
        _ => return Err(bad_request("Provide one destination namespace ID or path")),
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let (old_owner, old_slug) = id.rsplit_once('/').unwrap_or(("", ""));
    let (project,old_namespace,slug,display,role):(Uuid,i64,String,String,String)=sqlx::query_as(
        "SELECT p.id,p.namespace_id,p.name,a.display_name,a.role FROM forge_projects p JOIN project_access a ON a.id=p.id
        WHERE a.actor=$1 AND (p.api_id=$2 OR p.id=forge_project_for_route($3,$4)) FOR UPDATE OF p")
        .bind(&actor).bind(id.parse::<i64>().ok()).bind(old_owner).bind(old_slug).fetch_optional(&mut *tx).await
        .map_err(internal)?.ok_or_else(missing)?;
    if role != "owner" {
        return Err(issues::forbidden());
    }
    let (destination, path, allowed): (i64, String, bool) = sqlx::query_as(
        &format!("SELECT n.id,n.full_path,(NOT forge_group_archived(n.id) AND NOT forge_group_pending_deletion(n.id) AND ({ALLOWED})) FROM namespaces n JOIN namespace_access a ON a.namespace_id=n.id
         WHERE a.actor=$1 AND (n.id=$2 OR n.full_path=$3)"),
    )
    .bind(&actor)
    .bind(target.parse::<i64>().ok())
    .bind(&target)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if !allowed {
        return Err(issues::forbidden());
    }
    if destination == old_namespace {
        return Err(bad_request("Project is already in this namespace"));
    }
    super::admin_accounts::require_project_creation(&mut tx, &path, None).await?;
    ensure_registry_path_can_change(&mut tx, project).await?;
    let collision:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM forge_projects WHERE namespace_id=$1 AND (name=$2 OR coalesce(display_name,name)=$3))")
        .bind(destination).bind(&slug).bind(display).fetch_one(&mut *tx).await.map_err(internal)?;
    if collision {
        return Err(WebError(
            StatusCode::CONFLICT,
            "A project with this name or path exists in the destination",
        ));
    }
    // Assignment writers lock the account and recheck its access. Membership changes
    // also take the namespace transaction lock. Serialize everyone losing inherited access.
    sqlx::query(
        "SELECT u.username FROM accounts u JOIN project_access a ON a.actor=u.username
        WHERE a.id=$1 ORDER BY u.username FOR NO KEY UPDATE OF u",
    )
    .bind(project)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    // An account can gain access in the destination after its old role expired.
    // Remove any assignments left by a missed nightly expiration first.
    clear_inaccessible_assignments(&mut tx, project).await?;
    // These owners already hold the account locks above. The worker checks their
    // effective access after the queue and the namespace change commit together.
    sqlx::query(
        "INSERT INTO ci_schedule_owner_checks(owner)
         SELECT DISTINCT s.owner FROM ci_pipeline_schedules s WHERE s.project_id=$1 AND s.active
             AND EXISTS (SELECT FROM project_access a WHERE a.id=s.project_id AND a.actor=s.owner)
         ON CONFLICT DO NOTHING",
    )
    .bind(project)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    sqlx::query(
        "UPDATE forge_projects p SET owner=$2,
            shared_runners_enabled=p.shared_runners_enabled AND
                (n.shared_runners_enabled OR n.allow_descendants_override_disabled_shared_runners)
         FROM namespaces n WHERE p.id=$1 AND n.id=$3",
    )
    .bind(project)
    .bind(&path)
    .bind(destination)
    .execute(&mut *tx)
    .await
    .map_err(groups::route_error)?;
    clear_inaccessible_assignments(&mut tx, project).await?;
    let result: Project = sqlx::query_as(&format!(
        "SELECT {PROJECT_FIELDS} {PROJECT_FROM} WHERE p.id=$1 AND p.actor=$2"
    ))
    .bind(project)
    .bind(&actor)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(
        super::project_summary::full(&app, &actor, &result).await?,
    ))
}

pub(super) async fn ensure_registry_path_can_change(
    conn: &mut sqlx::PgConnection,
    project: Uuid,
) -> WebResult<()> {
    let has_registry: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM container_registry_repositories WHERE project_id=$1)",
    )
    .bind(project)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if has_registry {
        return Err(WebError(
            StatusCode::CONFLICT,
            "The project has Container Registry repositories that use its current path",
        ));
    }
    Ok(())
}

pub(super) async fn clear_inaccessible_assignments(
    conn: &mut sqlx::PgConnection,
    project: Uuid,
) -> WebResult<()> {
    for assignees in ["issue_assignees", "review_assignees"] {
        sqlx::query(&format!("DELETE FROM {assignees} s WHERE s.project_id=$1 AND NOT EXISTS
            (SELECT FROM project_access a WHERE a.id=s.project_id AND a.actor=coalesce(s.member_name,s.owner_name))"))
            .bind(project).execute(&mut *conn).await.map_err(internal)?;
    }
    Ok(())
}

#[derive(Deserialize)]
pub(super) struct Search {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
}
pub(super) async fn locations(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(search): Query<Search>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = search.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let (owner, slug) = id.rsplit_once('/').unwrap_or(("", ""));
    let (current,role):(i64,String)=sqlx::query_as("SELECT namespace_id,role FROM project_access WHERE actor=$1 AND (api_id=$2 OR id=forge_project_for_route($3,$4))")
        .bind(&actor).bind(id.parse::<i64>().ok()).bind(owner).bind(slug).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    if role != "owner" {
        return Err(issues::forbidden());
    }
    let term = search.search.unwrap_or_default();
    let filter=format!("FROM namespaces n JOIN namespace_access a ON n.id=a.namespace_id WHERE a.actor=$1 AND n.kind='group'
        AND n.id<>$2 AND ({ALLOWED}) AND (strpos(lower(n.full_path),lower($3))>0 OR strpos(lower(n.name),lower($3))>0)");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(current)
        .bind(&term)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows:Vec<(i64,String,String,String,String)>=sqlx::query_as(&format!("SELECT n.id,n.path,n.name,n.full_path,
        (SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality)
         FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
         JOIN namespaces ancestor ON ancestor.id=k.id) {filter}
        ORDER BY (lower(n.name)=lower($3) OR lower(n.full_path)=lower($3)) DESC,n.full_path,n.id LIMIT $4 OFFSET $5"))
        .bind(&actor).bind(current).bind(&term).bind(i64::from(page.size)).bind(page.offset() as i64).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let result = rows
        .into_iter()
        .map(|(id, path, name, full, full_name)| {
            serde_json::json!({"id":id,"name":name,"path":path,
        "full_path":full,"full_name":full_name,"avatar_url":Value::Null,"web_url":groups::web_url(&app,"group",&full)})
        })
        .collect();
    page.response(&app.origin, &uri, result, total as u64)
}
