mod archive;
mod lifecycle;
pub(crate) mod mfa;
mod settings;
pub(crate) mod shared_runners;
mod shares;
mod transfer;
use super::{Pagination, Project, VISIBLE_PROJECTS, bad_request, issues, project_page_sql};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
pub(crate) use lifecycle::purge_due;
pub(crate) use mfa::{mfa_requirement, start_mfa_grace};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;

pub(crate) fn route_error(error: sqlx::Error) -> WebError {
    if error
        .as_database_error()
        .is_some_and(|e| e.is_unique_violation())
    {
        WebError(
            StatusCode::CONFLICT,
            "Namespace or project path is already in use",
        )
    } else {
        internal(error)
    }
}
pub(crate) async fn lock(conn: &mut PgConnection) -> WebResult<()> {
    // Serialize ancestry and grant changes with administrator checks. Regular
    // repository traffic reads the effective grants without taking this lock.
    sqlx::query("SELECT pg_advisory_xact_lock(734902,1)")
        .execute(conn)
        .await
        .map_err(internal)?;
    Ok(())
}
pub(crate) async fn lock_shared(conn: &mut PgConnection) -> WebResult<()> {
    sqlx::query("SELECT pg_advisory_xact_lock_shared(734902,1)")
        .execute(conn)
        .await
        .map_err(internal)?;
    Ok(())
}

#[derive(Clone, Copy)]
enum Collection {
    Groups,
    Namespaces,
    Children,
    Descendants,
}
#[derive(Clone, Copy)]
struct AllMembers(bool);
#[derive(Clone, Copy)]
struct SharedOnly(bool);
pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(shares::routes())
        .route(
            "/groups",
            get(list).post(create).layer(Extension(Collection::Groups)),
        )
        .route(
            "/groups/{group}",
            get(detail)
                .put(edit)
                .delete(lifecycle::delete)
                .layer(Extension(Collection::Groups)),
        )
        .route(
            "/groups/{group}/restore",
            axum::routing::post(lifecycle::restore),
        )
        .route(
            "/groups/{group}/transfer",
            axum::routing::post(transfer::schedule),
        )
        .route(
            "/groups/{group}/transfer_locations",
            get(transfer::locations),
        )
        .route(
            "/namespaces",
            get(list).layer(Extension(Collection::Namespaces)),
        )
        .route("/namespaces/{group}/exists", get(namespace_exists))
        .route(
            "/namespaces/{group}",
            get(detail).layer(Extension(Collection::Namespaces)),
        )
        .route(
            "/groups/{group}/subgroups",
            get(children).layer(Extension(Collection::Children)),
        )
        .route(
            "/groups/{group}/descendant_groups",
            get(children).layer(Extension(Collection::Descendants)),
        )
        .route(
            "/groups/{group}/archive",
            axum::routing::post(archive::change).layer(Extension(true)),
        )
        .route(
            "/groups/{group}/unarchive",
            axum::routing::post(archive::change).layer(Extension(false)),
        )
        .route(
            "/groups/{group}/projects",
            get(projects).layer(Extension(SharedOnly(false))),
        )
        .route(
            "/groups/{group}/projects/shared",
            get(projects).layer(Extension(SharedOnly(true))),
        )
        .route(
            "/groups/{group}/members",
            get(members)
                .post(add_member)
                .layer(Extension(AllMembers(false))),
        )
        .route(
            "/groups/{group}/members/all",
            get(members).layer(Extension(AllMembers(true))),
        )
        .route(
            "/groups/{group}/members/{user}",
            get(member)
                .put(change_member)
                .delete(remove_member)
                .layer(Extension(AllMembers(false))),
        )
        .route(
            "/groups/{group}/members/all/{user}",
            get(member).layer(Extension(AllMembers(true))),
        )
}
#[derive(sqlx::FromRow)]
pub(super) struct Namespace {
    pub(super) id: i64,
    pub(super) archived: bool,
    pub(super) description: Option<String>,
    default_branch_name: Option<String>,
    pub(super) deletion_marked_at: Option<chrono::DateTime<chrono::Utc>>,
    pub(super) pending_deletion: bool,
    pub(super) permanent_deletion_date: Option<chrono::NaiveDate>,
    pub(super) created_at: Option<chrono::DateTime<chrono::Utc>>,
    pub(super) path: String,
    pub(super) name: String,
    pub(super) full_path: String,
    personal_owner_id: Option<i64>,
    kind: String,
    pub(super) visibility: String,
    pub(super) parent_id: Option<i64>,
    pub(super) access_level: i32,
    pub(super) full_name: String,
    pub(super) project_creation_level: String,
    pub(super) subgroup_creation_level: String,
    require_two_factor_authentication: bool,
    require_two_factor_authentication_from_ancestor: bool,
    two_factor_grace_period: i32,
    lfs_enabled: bool,
    pub(super) request_access_enabled: bool,
    allow_mfa_for_subgroups: bool,
    shared_runners_enabled: bool,
    allow_descendants_override_disabled_shared_runners: bool,
}
pub(super) fn web_url(app: &App, kind: &str, path: &str) -> String {
    if kind == "group" {
        format!("{}groups/{path}", app.origin)
    } else {
        format!("{}?namespace={path}", app.origin)
    }
}
impl Namespace {
    pub(super) fn can_push_initial_commit(&self) -> bool {
        !self.archived
            && !self.pending_deletion
            && self.access_level >= i32::from(crate::access::Permission::Maintain.level())
    }

    fn json(&self, app: &App) -> Value {
        let mut group = self.group_json(app);
        group["require_two_factor_authentication_from_ancestor"] =
            json!(self.require_two_factor_authentication_from_ancestor);
        group
    }

    fn group_json(&self, app: &App) -> Value {
        let mut group = self.base_json(app, false);
        group["default_branch"] = json!(self.default_branch_name);
        group["shared_runners_setting"] = json!(self.shared_runners_setting());
        group
    }

    fn summary_json(&self, app: &App) -> Value {
        let mut namespace = self.base_json(app, true);
        namespace["kind"] = json!(self.kind);
        if self.kind == "group" {
            namespace["access_level"] = json!(self.access_level);
        }
        namespace
    }

    fn base_json(&self, app: &App, namespace: bool) -> Value {
        let url = if self.kind == "user" {
            format!("{}{}", app.origin, self.full_path)
        } else {
            web_url(app, &self.kind, &self.full_path)
        };
        let mut value = json!({"id":self.id,"name":self.name,"path":self.path,"full_path":self.full_path,
            "parent_id":self.parent_id,"web_url":url});
        if self.kind == "group" {
            value["full_name"] = json!(self.full_name);
            value["visibility"] = json!(self.visibility);
            value["avatar_url"] = Value::Null;
            value["created_at"] = json!(self.created_at);
            value["request_access_enabled"] = json!(self.request_access_enabled);
            value["lfs_enabled"] = json!(self.lfs_enabled);
            value["archived"] = json!(self.archived);
            value["description"] = json!(self.description);
            value["marked_for_deletion_on"] =
                json!(self.deletion_marked_at.map(|t| t.date_naive()));
            if namespace || self.pending_deletion {
                value["pending_deletion"] = json!(self.pending_deletion);
                value["permanent_deletion_date"] = json!(self.permanent_deletion_date);
            }
            value["project_creation_level"] = json!(self.project_creation_level);
            value["subgroup_creation_level"] = json!(self.subgroup_creation_level);
            value["require_two_factor_authentication"] =
                json!(self.require_two_factor_authentication);
            value["two_factor_grace_period"] = json!(self.two_factor_grace_period);
        } else {
            let avatar = self
                .personal_owner_id
                .map(|id| format!("{}api/v4/users/{id}/avatar", app.origin));
            value["avatar_url"] = json!(avatar);
        }
        value
    }
}
const SELECT:&str="SELECT n.id,n.path,n.name,n.full_path,n.kind,n.visibility,forge_group_archived(n.id) AS archived,n.created_at,n.parent_id,coalesce(a.access_level,0) AS access_level,n.project_creation_level,n.subgroup_creation_level,n.require_two_factor_authentication,n.two_factor_grace_period,n.lfs_enabled,n.request_access_enabled,n.allow_mfa_for_subgroups,
    n.parent_id IS NOT NULL AND EXISTS(SELECT FROM namespaces p WHERE p.id=ANY(n.traversal_ids)
        AND p.id<>n.id AND p.require_two_factor_authentication) AS require_two_factor_authentication_from_ancestor,
    CASE WHEN n.kind='user' THEN (SELECT u.api_id FROM accounts u WHERE u.username=n.personal_owner) END AS personal_owner_id,
    n.shared_runners_enabled,n.allow_descendants_override_disabled_shared_runners,
    (SELECT d.description FROM namespace_details d WHERE d.namespace_id=n.id) AS description,
    (SELECT s.default_branch_name FROM namespace_settings s WHERE s.namespace_id=n.id) AS default_branch_name,
    n.deletion_marked_at,forge_group_pending_deletion(n.id) AS pending_deletion,
    (n.deletion_marked_at AT TIME ZONE 'UTC')::date+forge_deletion_days() AS permanent_deletion_date,
    (SELECT string_agg(p.name,' / ' ORDER BY k.ordinality) FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
    JOIN namespaces p ON p.id=k.id) AS full_name";
const FROM: &str = "FROM namespaces n JOIN namespace_access a ON a.namespace_id=n.id
    WHERE a.actor=$1 AND n.kind<>'project'";
const READABLE: &str =
    "FROM namespaces n LEFT JOIN namespace_access a ON a.namespace_id=n.id AND a.actor=$1
    WHERE (a.access_level IS NOT NULL OR (n.kind='group' AND (n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1)))))";
pub(crate) const VISIBLE_GROUPS: &str =
    "FROM namespaces n LEFT JOIN namespace_membership a ON a.namespace_id=n.id AND a.actor=$1
    WHERE (a.access_level IS NOT NULL OR (n.kind='group' AND (
        n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1))
        OR EXISTS(SELECT FROM project_membership p
                  JOIN namespaces project_ns ON project_ns.id=p.namespace_id
                  WHERE n.id=ANY(project_ns.traversal_ids) AND p.actor=$1 AND p.direct_level IS NOT NULL))))";

pub(super) async fn visible_access(db: &sqlx::PgPool, actor: &str, path: &str) -> WebResult<i32> {
    sqlx::query_scalar(&format!(
        "SELECT coalesce(a.access_level,0) {VISIBLE_GROUPS} AND n.kind='group' AND n.full_path=$2"
    ))
    .bind(actor)
    .bind(path)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn viewer(app: &App, headers: &HeaderMap, groups: bool) -> WebResult<String> {
    if groups {
        return super::viewer(app, headers).await;
    }
    identify_v4(&app.db, headers).await
}

#[derive(Deserialize)]
struct NamespaceParent {
    parent_id: Option<String>,
}

async fn namespace_exists(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<String>,
    Query(query): Query<NamespaceParent>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    if path.contains('/') {
        return Err(bad_request("Invalid namespace path"));
    }
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let full_path = match query.parent_id.filter(|value| !value.is_empty()) {
        Some(id) => format!(
            "{}/{}",
            lookup(&mut conn, &actor, &id, true).await?.full_path,
            path
        ),
        None => path,
    };
    // Each sibling can reserve a path and a display name. One more
    // candidate than the number of reserved strings guarantees a free one.
    let suggestion: Option<String> = sqlx::query_scalar(
        "WITH occupied AS (
            SELECT path,parent_id FROM namespaces WHERE full_path=lower($1) AND kind<>'project'
         ), reserved AS (
            SELECT DISTINCT lower(value) AS value FROM namespaces n
            JOIN occupied o ON n.parent_id IS NOT DISTINCT FROM o.parent_id
            CROSS JOIN LATERAL (VALUES (n.path), (n.name)) AS names(value)
            WHERE n.kind<>'project'
         ), candidates AS (
            SELECT i, left(o.path,64-length(i::text)) || i::text AS candidate
            FROM occupied o CROSS JOIN generate_series(1,(SELECT count(*)+1 FROM reserved)) i
         )
         SELECT candidate FROM candidates
         WHERE NOT EXISTS (SELECT FROM reserved WHERE value=candidate)
         ORDER BY i LIMIT 1",
    )
    .bind(full_path)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?;
    Ok(Json(
        json!({"exists":suggestion.is_some(),"suggests":suggestion.into_iter().collect::<Vec<_>>()}),
    ))
}

pub(super) async fn lookup(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
    groups: bool,
) -> WebResult<Namespace> {
    lookup_from(conn, actor, id, groups, FROM).await
}

pub(super) async fn web_group(db: &sqlx::PgPool, actor: &str, path: &str) -> WebResult<Namespace> {
    sqlx::query_as(&format!(
        "{SELECT} {VISIBLE_GROUPS} AND n.kind='group' AND n.full_path=$2"
    ))
    .bind(actor)
    .bind(path)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

pub(super) async fn frecent_groups(db: &sqlx::PgPool, actor: &str) -> WebResult<Vec<Namespace>> {
    // Include both direct group visits and visits to visible projects.
    // Recheck access after revocation even for recently visited groups.
    sqlx::query_as(&format!(
        "WITH activity AS (
            SELECT coalesce(v.group_id,p.namespace_id) AS namespace_id,
                   count(*) AS visits, max(v.visited_at) AS latest
            FROM navigation_namespace_visits v
            LEFT JOIN forge_visible_projects($1) p ON p.id=v.project_id
            WHERE v.username=$1 AND v.visited_at > now() - interval '3 months'
              AND (v.group_id IS NOT NULL OR p.id IS NOT NULL)
            GROUP BY coalesce(v.group_id,p.namespace_id)
        ) {SELECT} {VISIBLE_GROUPS} AND n.kind='group' AND n.id IN (SELECT namespace_id FROM activity)
        ORDER BY (SELECT visits FROM activity WHERE namespace_id=n.id) DESC,
                 (SELECT latest FROM activity WHERE namespace_id=n.id) DESC,n.id LIMIT 5"
    )).bind(actor).fetch_all(db).await.map_err(internal)
}

pub(super) async fn profile_group_nodes(
    db: &sqlx::PgPool,
    actor: &str,
    search: Option<String>,
) -> WebResult<Vec<Namespace>> {
    sqlx::query_as(&format!(
        "{SELECT} {VISIBLE_GROUPS} AND n.kind='group' AND a.access_level IS NOT NULL
         AND ($2::text IS NULL OR strpos(lower(n.name),lower($2))>0 OR strpos(lower(n.full_path),lower($2))>0)
         ORDER BY lower(n.name),n.id LIMIT 100"
    )).bind(actor).bind(search).fetch_all(db).await.map_err(internal)
}

pub(super) async fn planning(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
) -> WebResult<Namespace> {
    let group = lookup_from(conn, actor, id, true, VISIBLE_GROUPS).await?;
    if group.visibility == "private" && group.access_level == 0 {
        return Err(missing());
    }
    Ok(group)
}

pub(super) async fn variable_owner(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
) -> WebResult<i64> {
    lock_shared(conn).await?;
    let group = lookup_from(conn, actor, id, true, READABLE).await?;
    require_owner(&group)?;
    if group.archived || group.pending_deletion {
        return Err(issues::forbidden());
    }
    Ok(group.id)
}

async fn lookup_from(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
    groups: bool,
    scope: &str,
) -> WebResult<Namespace> {
    sqlx::query_as(&format!(
        "{SELECT} {scope} AND (n.id=$2 OR n.full_path=$3) AND (NOT $4 OR n.kind='group')"
    ))
    .bind(actor)
    .bind(id.parse::<i64>().ok())
    .bind(id)
    .bind(groups)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(|| {
        if groups {
            lifecycle::not_found()
        } else {
            missing()
        }
    })
}
#[derive(Deserialize)]
struct Filter {
    #[serde(default, deserialize_with = "super::boolean")]
    full_path_search: bool,
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
    #[serde(default, deserialize_with = "super::boolean")]
    top_level_only: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    owned: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    include_subgroups: bool,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    with_shared: Option<bool>,
    #[serde(default, deserialize_with = "super::boolean")]
    simple: bool,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    active: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    archived: Option<bool>,
}
async fn listing(
    app: &App,
    headers: HeaderMap,
    uri: axum::http::Uri,
    q: Filter,
    collection: Collection,
    parent: Option<String>,
) -> WebResult<Response> {
    let groups = !matches!(collection, Collection::Namespaces);
    let actor = viewer(app, &headers, groups).await?;
    let source = if groups { VISIBLE_GROUPS } else { FROM };
    let page = q.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let parent = if let Some(id) = parent {
        Some(lookup_from(&mut tx, &actor, &id, true, source).await?.id)
    } else {
        None
    };
    let scope = match collection {
        Collection::Groups => "AND n.kind='group' AND $2::bigint IS NULL",
        Collection::Namespaces => "AND $2::bigint IS NULL",
        Collection::Children => "AND n.kind='group' AND n.parent_id=$2",
        Collection::Descendants => "AND n.kind='group' AND n.id<>$2 AND $2=ANY(n.traversal_ids)",
    };
    let path = if groups || q.full_path_search {
        "n.full_path"
    } else {
        "n.path"
    };
    let filter = format!(
        "{source} {scope} AND (NOT $3 OR n.parent_id IS NULL) AND (NOT $4 OR a.access_level=50)
        AND (strpos(lower({path}),lower($5))>0 OR strpos(lower(n.name),lower($5))>0)
        AND ($6::boolean IS NULL OR (NOT forge_group_archived(n.id) AND NOT forge_group_pending_deletion(n.id))=$6)
        AND ($7::boolean IS NULL OR forge_group_archived(n.id)=$7)"
    );
    let search = q.search.unwrap_or_default();
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(parent)
        .bind(q.top_level_only)
        .bind(q.owned)
        .bind(&search)
        .bind(q.active)
        .bind(q.archived)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Namespace> = sqlx::query_as(&format!(
        "{SELECT} {filter} ORDER BY n.full_path,n.id LIMIT $8 OFFSET $9"
    ))
    .bind(actor)
    .bind(parent)
    .bind(q.top_level_only)
    .bind(q.owned)
    .bind(search)
    .bind(q.active)
    .bind(q.archived)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.iter()
            .map(|n| {
                if groups {
                    n.group_json(app)
                } else {
                    n.summary_json(app)
                }
            })
            .collect(),
        total as u64,
    )
}
async fn list(
    State(app): State<App>,
    Extension(k): Extension<Collection>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    listing(&app, headers, uri, q, k, None).await
}
async fn children(
    State(app): State<App>,
    Extension(k): Extension<Collection>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    listing(&app, headers, uri, q, k, Some(id)).await
}
#[derive(Deserialize)]
struct GroupDetail {
    with_projects: Option<String>,
}

async fn detail(
    State(app): State<App>,
    Extension(k): Extension<Collection>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let groups = matches!(k, Collection::Groups);
    let actor = viewer(&app, &headers, groups).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let ns = lookup_from(
        &mut tx,
        &actor,
        &id,
        groups,
        if groups { VISIBLE_GROUPS } else { FROM },
    )
    .await?;
    if !groups {
        return Ok(Json(ns.summary_json(&app)).into_response());
    }
    // Grape applies the default to a blank value and accepts specific case variants.
    let Ok(Query(query)) = Query::<GroupDetail>::try_from_uri(&uri) else {
        return Ok(super::parameter_error("with_projects is invalid").into_response());
    };
    let with_projects = match query.with_projects.as_deref() {
        None
        | Some(
            "" | "1" | "on" | "On" | "ON" | "t" | "true" | "True" | "TRUE" | "T" | "y" | "yes"
            | "Yes" | "YES" | "Y",
        ) => true,
        Some(
            "0" | "off" | "Off" | "OFF" | "f" | "false" | "False" | "FALSE" | "F" | "n" | "no"
            | "No" | "NO" | "N",
        ) => false,
        Some(_) => return Ok(super::parameter_error("with_projects is invalid").into_response()),
    };
    let Json(mut group) = shares::detail(&app, &mut tx, &actor, &ns).await?;
    if !with_projects {
        return Ok(Json(group).into_response());
    }

    // API v4 embeds two independently capped lists, without descendants.
    // Skip the visibility query for each empty collection. These indexed
    // existence checks share the read snapshot and never authorize a row.
    let (has_direct, has_shared): (bool, bool) = sqlx::query_as(
        "SELECT EXISTS(SELECT 1 FROM forge_projects WHERE namespace_id=$1 AND ready),
                EXISTS(SELECT 1 FROM project_group_links
                       WHERE group_id=$1 AND forge_membership_active(expires_at))",
    )
    .bind(ns.id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let direct = if has_direct {
        embedded_projects(&mut tx, &actor, ns.id, false).await?
    } else {
        Vec::new()
    };
    let shared = if has_shared && !ns.pending_deletion {
        embedded_projects(&mut tx, &actor, ns.id, true).await?
    } else {
        Vec::new()
    };
    tx.commit().await.map_err(internal)?;
    for (key, rows) in [("projects", direct), ("shared_projects", shared)] {
        let mut items = if rows.is_empty() {
            Vec::new()
        } else {
            super::project_summary::page(&app, &actor, &rows, actor.is_empty()).await?
        };
        // GroupDetail uses Project, not ProjectWithAccess.
        for item in &mut items {
            if let Some(fields) = item.as_object_mut() {
                fields.remove("permissions");
            }
        }
        group[key] = Value::Array(items);
    }
    Ok(Json(group).into_response())
}

async fn embedded_projects(
    conn: &mut PgConnection,
    actor: &str,
    group: i64,
    shared: bool,
) -> WebResult<Vec<Project>> {
    let filter = if shared {
        format!(
            "{VISIBLE_PROJECTS} JOIN project_group_links l ON l.project_id=p.api_id
                 WHERE p.actor=$1 AND l.group_id=$2 AND forge_membership_active(l.expires_at)"
        )
    } else {
        format!("{VISIBLE_PROJECTS} WHERE p.actor=$1 AND n.id=$2")
    };
    sqlx::query_as(&project_page_sql(&filter, "DESC", "LIMIT 100"))
        .bind(actor)
        .bind(group)
        .fetch_all(conn)
        .await
        .map_err(internal)
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct NewGroup {
    // CE accepts this parameter on creation but inherits both flags from the parent.
    #[serde(rename = "shared_runners_setting")]
    _shared_runners_setting: Option<serde::de::IgnoredAny>,
    #[serde(default, deserialize_with = "super::boolean")]
    require_two_factor_authentication: bool,
    two_factor_grace_period: Option<i32>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    lfs_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    request_access_enabled: Option<bool>,
    avatar: Option<String>,
    description: Option<String>,
    default_branch: Option<String>,
    name: String,
    path: String,
    parent_id: Option<i64>,
    visibility: Option<String>,
    #[serde(rename = "setup_for_company")]
    _setup_for_company: Option<serde::de::IgnoredAny>,
    #[serde(rename = "jobs_to_be_done")]
    _jobs_to_be_done: Option<serde::de::IgnoredAny>,
    #[serde(skip)]
    web_company: Option<bool>,
    #[serde(skip)]
    web_purpose: Option<String>,
    #[serde(flatten)]
    levels: CreationLevels,
}
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct EditGroup {
    shared_runners_setting: Option<Value>,
    name: Option<String>,
    description: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    default_branch: Option<Option<String>>,
    path: Option<String>,
    visibility: Option<String>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    require_two_factor_authentication: Option<bool>,
    two_factor_grace_period: Option<i32>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    lfs_enabled: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    request_access_enabled: Option<bool>,
    #[serde(flatten)]
    levels: CreationLevels,
}
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct CreationLevels {
    project_creation_level: Option<String>,
    subgroup_creation_level: Option<String>,
}
impl CreationLevels {
    fn validate(&self) -> WebResult<()> {
        if self
            .project_creation_level
            .as_deref()
            .is_some_and(|s| !matches!(s, "noone" | "owner" | "maintainer" | "developer"))
            || self
                .subgroup_creation_level
                .as_deref()
                .is_some_and(|s| !matches!(s, "owner" | "maintainer"))
        {
            return Err(bad_request("Unsupported creation level"));
        }
        Ok(())
    }
}
fn require_owner(ns: &Namespace) -> WebResult<()> {
    if ns.access_level == 50 {
        Ok(())
    } else {
        Err(issues::forbidden())
    }
}
pub(crate) fn validate_name(name: &str) -> WebResult<()> {
    if name.trim().is_empty() || name.len() > 255 || name.chars().any(char::is_control) {
        return Err(bad_request("Invalid group name"));
    }
    Ok(())
}

fn group_default_branch(value: Option<&str>) -> WebResult<Option<&str>> {
    let branch = value.filter(|name| !name.trim().is_empty());
    if branch.is_some_and(|name| name.chars().count() > 255 || name.chars().any(char::is_control)) {
        return Err(bad_request("Invalid group default branch"));
    }
    Ok(branch)
}

#[derive(Deserialize)]
pub(super) struct GroupForm {
    #[serde(rename = "group[name]")]
    name: String,
    #[serde(rename = "group[path]")]
    path: String,
    #[serde(rename = "group[parent_id]")]
    parent: Option<String>,
    #[serde(rename = "group[visibility_level]")]
    visibility: super::dashboard::Visibility,
    #[serde(rename = "group[setup_for_company]")]
    company: Option<bool>,
    #[serde(rename = "group[jobs_to_be_done]")]
    purpose: Option<String>,
}

pub(super) async fn create_from_form(
    app: State<App>,
    headers: HeaderMap,
    axum::Form(form): axum::Form<GroupForm>,
) -> WebResult<axum::response::Redirect> {
    let input = NewGroup {
        name: form.name,
        path: form.path,
        visibility: Some(form.visibility.name()),
        parent_id: form
            .parent
            .filter(|s| !s.is_empty())
            .map(|s| s.parse())
            .transpose()
            .map_err(|_| bad_request("Invalid group ID"))?,
        web_company: form.company,
        web_purpose: match form.purpose.as_deref() {
            None | Some("") => None,
            Some("basics" | "move_repository" | "code_storage" | "exploring" | "ci" | "other") => {
                form.purpose
            }
            _ => return Err(bad_request("Invalid group purpose")),
        },
        ..Default::default()
    };
    let (_, Json(group)) = create(app, headers, super::input::Input(input)).await?;
    Ok(axum::response::Redirect::to(
        group["web_url"].as_str().ok_or_else(missing)?,
    ))
}

async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    crate::v4::input::Input(input): crate::v4::input::Input<NewGroup>,
) -> WebResult<(StatusCode, Json<Value>)> {
    if input
        .avatar
        .as_deref()
        .is_some_and(|avatar| !avatar.is_empty())
    {
        return Err(bad_request("Avatar uploads are unavailable"));
    }
    let (actor, token) = crate::access::authenticated_v4(&app.db, &headers).await?;
    validate_name(&input.name)?;
    let branch = group_default_branch(input.default_branch.as_deref())?;
    if let Some(text) = &input.description {
        issues::validate_text(text, 2000, false)?;
    }
    input.levels.validate()?;
    mfa::validate_grace(input.two_factor_grace_period)?;
    let visibility = input.visibility.as_deref().unwrap_or("private");
    if !crate::namespaces::group_slug(&input.path, input.parent_id.is_none())
        || !matches!(visibility, "private" | "internal" | "public")
    {
        return Err(bad_request("Invalid group path or visibility"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock(&mut tx).await?;
    crate::access::lock_token(&mut tx, &actor, &token).await?;
    if super::resource_credentials::bot_account(&mut tx, &actor).await? {
        return Err(super::resource_credentials::ROLE_DENIED);
    }
    let (runners_enabled, allow_override) = if let Some(id) = input.parent_id {
        let parent = lookup(&mut tx, &actor, &id.to_string(), true).await?;
        if parent.archived || parent.pending_deletion {
            return Err(lifecycle::forbidden());
        }
        if (visibility == "public" && parent.visibility != "public")
            || (visibility == "internal" && parent.visibility == "private")
        {
            return Err(bad_request(
                "A subgroup cannot be more visible than its parent",
            ));
        }
        let minimum = if parent.subgroup_creation_level == "maintainer" {
            40
        } else {
            50
        };
        if parent.access_level < minimum {
            return Err(issues::forbidden());
        }
        if parent.full_path.split('/').count() >= 20 {
            return Err(bad_request("Namespace depth exceeds 20"));
        }
        if input.require_two_factor_authentication {
            mfa::validate_parent(&mut tx, parent.id).await?;
        }
        (
            parent.shared_runners_enabled,
            parent.allow_descendants_override_disabled_shared_runners,
        )
    } else {
        super::admin_accounts::require_group_creation(&mut tx, &actor).await?;
        (true, false)
    };
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO namespaces(kind,path,name,parent_id,project_creation_level,subgroup_creation_level,visibility,setup_for_company,jobs_to_be_done,require_two_factor_authentication,two_factor_grace_period,description,lfs_enabled,
            shared_runners_enabled,allow_descendants_override_disabled_shared_runners,request_access_enabled,default_branch_name)
         VALUES('group',$1,$2,$3,coalesce($4,'developer'),coalesce($5,'maintainer'),$6,$7,$8,$9,coalesce($10,48),$11,coalesce($12,true),$13,$14,coalesce($15,true),$16) RETURNING id",
    )
    .bind(input.path)
    .bind(input.name)
    .bind(input.parent_id)
    .bind(input.levels.project_creation_level)
    .bind(input.levels.subgroup_creation_level)
    .bind(visibility).bind(input.web_company).bind(input.web_purpose)
    .bind(input.require_two_factor_authentication).bind(input.two_factor_grace_period)
    .bind(input.description).bind(input.lfs_enabled)
    .bind(runners_enabled).bind(allow_override).bind(input.request_access_enabled)
    .bind(branch)
    .fetch_one(&mut *tx)
    .await
    .map_err(route_error)?;
    {
        sqlx::query(
            "INSERT INTO group_members(namespace_id,username,access_level) VALUES($1,$2,50)",
        )
        .bind(id)
        .bind(&actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    let group = lookup(&mut tx, &actor, &id.to_string(), true).await?;
    let response = shares::detail(&app, &mut tx, &actor, &group).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, response))
}
async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::Input(input): crate::v4::input::Input<EditGroup>,
) -> super::input::WriteResult<Json<Value>> {
    if let Some(name) = &input.name {
        validate_name(name)?;
    }
    let branch = group_default_branch(input.default_branch.as_ref().and_then(Option::as_deref))?;
    if let Some(text) = &input.description {
        issues::validate_text(text, 2000, false)?;
    }
    input.levels.validate()?;
    mfa::validate_grace(input.two_factor_grace_period)?;
    let (mut tree, actor, group) = lifecycle::acquire(&app, &headers, &id).await?;
    lifecycle::edit(&mut tree, &group, &input).await?;
    let mut tx = tree.tx;
    if input.require_two_factor_authentication == Some(true)
        && let Some(parent) = group.parent_id
    {
        mfa::validate_parent(&mut tx, parent).await?;
    }
    if let Some(setting) = input.shared_runners_setting {
        shared_runners::edit(&mut tx, &group, setting).await?;
    }
    sqlx::query("UPDATE namespaces SET name=coalesce($2,name),project_creation_level=coalesce($3,project_creation_level),subgroup_creation_level=coalesce($4,subgroup_creation_level),require_two_factor_authentication=coalesce($5,require_two_factor_authentication),two_factor_grace_period=coalesce($6,two_factor_grace_period),description=coalesce($7,description),visibility=coalesce($8,visibility),lfs_enabled=coalesce($9,lfs_enabled),request_access_enabled=coalesce($10,request_access_enabled),
        default_branch_name=CASE WHEN $11 THEN $12 ELSE default_branch_name END WHERE id=$1")
        .bind(group.id)
        .bind(input.name)
        .bind(input.levels.project_creation_level)
        .bind(input.levels.subgroup_creation_level)
        .bind(input.require_two_factor_authentication)
        .bind(input.two_factor_grace_period)
        .bind(input.description.as_deref())
        .bind(input.visibility)
        .bind(input.lfs_enabled)
        .bind(input.request_access_enabled)
        .bind(input.default_branch.is_some())
        .bind(branch)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if let Some(description) = input.description.as_deref() {
        let changed: bool = sqlx::query_scalar(
            "SELECT description IS DISTINCT FROM $2 FROM namespace_details
             WHERE namespace_id=$1 FOR UPDATE",
        )
        .bind(group.id)
        .bind(description)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if changed {
            sqlx::query(
                "UPDATE namespace_details SET description=$2,description_html=NULL,
                 cached_markdown_version=NULL,updated_at=statement_timestamp() WHERE namespace_id=$1",
            )
            .bind(group.id)
            .bind(description)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        }
    }
    if input.default_branch.is_some() {
        // The namespace trigger skips unchanged values, even after a direct CE edit.
        let current: Option<String> = sqlx::query_scalar(
            "SELECT default_branch_name FROM namespace_settings WHERE namespace_id=$1 FOR UPDATE",
        )
        .bind(group.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        if current.as_deref() != branch {
            sqlx::query(
                "UPDATE namespace_settings SET default_branch_name=$2,updated_at=statement_timestamp()
                 WHERE namespace_id=$1",
            )
            .bind(group.id)
            .bind(branch)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        }
    }
    let group = lifecycle::owner(&mut tx, &actor, &group.id.to_string()).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(group.json(&app)))
}
fn project_filter() -> String {
    format!("{VISIBLE_PROJECTS} WHERE p.actor=$1
      AND (($3 AND (n.id=$2 OR ($4 AND $2=ANY(n.traversal_ids))))
           OR ($5 AND EXISTS(SELECT 1 FROM project_group_links l JOIN namespaces g ON g.id=l.group_id
               WHERE l.project_id=p.api_id AND (g.id=$2 OR ($4 AND $2=ANY(g.traversal_ids)))
                 AND forge_membership_active(l.expires_at) AND NOT forge_group_pending_deletion(g.id))))
      AND (strpos(lower(p.name),lower($6))>0 OR strpos(lower(p.display_name),lower($6))>0)")
}

async fn projects(
    State(app): State<App>,
    Extension(SharedOnly(only_shared)): Extension<SharedOnly>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let page = q.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let ns = lookup_from(&mut tx, &actor, &id, true, VISIBLE_GROUPS).await?;
    let filter = project_filter();
    let include_children = q.include_subgroups && !only_shared;
    let shared = only_shared || q.with_shared.unwrap_or(true);
    let search = q.search.unwrap_or_default();
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(ns.id)
        .bind(!only_shared)
        .bind(include_children)
        .bind(shared)
        .bind(&search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Project> =
        sqlx::query_as(&project_page_sql(&filter, "ASC", "LIMIT $7 OFFSET $8"))
            .bind(&actor)
            .bind(ns.id)
            .bind(!only_shared)
            .bind(include_children)
            .bind(shared)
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
fn member_from(all: bool) -> &'static str {
    if all {
        // CE selects one grant for the entire response. Prefer a direct grant
        // on equal access, even if an inherited grant has a longer term.
        "FROM namespace_membership g JOIN accounts u ON u.username=g.actor
         LEFT JOIN LATERAL (
            SELECT m.created_at,m.expires_at
            FROM namespaces n JOIN group_members m ON m.namespace_id=ANY(n.traversal_ids)
            WHERE n.id=g.namespace_id AND n.kind='group' AND m.username=u.username
              AND m.access_level=g.access_level AND forge_membership_active(m.expires_at)
            ORDER BY (m.namespace_id=n.id) DESC,m.expires_at DESC NULLS FIRST,m.created_at
            LIMIT 1
         ) selected ON true WHERE g.namespace_id=$1"
    } else {
        "FROM group_members g JOIN accounts u ON u.username=g.username WHERE g.namespace_id=$1 AND forge_membership_active(g.expires_at)"
    }
}
#[derive(sqlx::FromRow, serde::Serialize)]
pub(super) struct Member {
    id: i64,
    username: String,
    name: String,
    public_email: Option<String>,
    access_level: i32,
    state: String,
    locked: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    two_factor_enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    created_at: Option<String>,
    expires_at: Option<chrono::NaiveDate>,
}
fn member_email() -> &'static str {
    static EMAIL: std::sync::LazyLock<String> = std::sync::LazyLock::new(|| {
        format!(
            "CASE WHEN NOT u.resource_bot THEN {} END",
            super::profiles::PUBLIC_EMAIL
        )
    });
    EMAIL.as_str()
}
fn member_select(all: bool, viewer_bind: u8) -> String {
    format!(
        "SELECT u.api_id AS id,u.username,coalesce(u.display_name,u.username) AS name,
         {} AS public_email,g.access_level,'active'::text AS state,
         CASE WHEN EXISTS(
             SELECT FROM accounts v WHERE v.username=${viewer_bind} AND NOT v.blocked
             AND (v.instance_admin OR EXISTS(
                 SELECT FROM namespace_membership a
                 WHERE a.namespace_id=$1 AND a.actor=v.username AND a.access_level=50
             ))
         ) THEN EXISTS(SELECT FROM account_totp WHERE id=u.api_id AND last_counter IS NOT NULL)
         END AS two_factor_enabled,
         coalesce(u.login_locked_until>statement_timestamp(),false) AS locked,{}",
        member_email(),
        member_dates(all)
    )
}
const DIRECT_DATES: &str = r#"to_char(g.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at,g.expires_at"#;
fn member_dates(all: bool) -> &'static str {
    if all {
        // A share-only grant has a term but no membership in the hierarchy.
        r#"to_char(selected.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at,
           CASE WHEN selected.created_at IS NOT NULL THEN selected.expires_at
                ELSE (SELECT until_date FROM forge_group_member_term(g.namespace_id,u.username))
           END AS expires_at"#
    } else {
        DIRECT_DATES
    }
}
async fn member_row(
    db: &mut PgConnection,
    group: i64,
    user: i64,
    all: bool,
    actor: &str,
) -> WebResult<Member> {
    sqlx::query_as(&format!(
        "{} {} AND u.api_id=$2",
        member_select(all, 3),
        member_from(all)
    ))
    .bind(group)
    .bind(user)
    .bind(actor)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}
#[derive(serde::Serialize)]
struct ListedMember {
    #[serde(flatten)]
    member: Member,
    web_url: String,
    avatar_url: String,
}
impl Member {
    fn with_profile(self, app: &App) -> ListedMember {
        ListedMember {
            web_url: format!("{}{}", app.origin, self.username),
            avatar_url: format!("{}api/v4/users/{}/avatar", app.origin, self.id),
            member: self,
        }
    }
}
#[derive(Deserialize)]
struct MemberFilter {
    #[serde(flatten)]
    pagination: Pagination,
    query: Option<String>,
}
pub(super) async fn visible_members_group(
    db: &mut PgConnection,
    actor: &str,
    id: &str,
) -> WebResult<Namespace> {
    let group = lookup_from(db, actor, id, true, VISIBLE_GROUPS).await?;
    if group.access_level == 0 {
        // A direct project member can navigate the private group without reading its members.
        let visible = group.visibility == "public"
            || group.visibility == "internal"
                && sqlx::query_scalar("SELECT forge_can_read_internal($1)")
                    .bind(actor)
                    .fetch_one(db)
                    .await
                    .map_err(internal)?;
        if !visible {
            return Err(issues::forbidden());
        }
    }
    Ok(group)
}
async fn members(
    State(app): State<App>,
    Extension(AllMembers(all)): Extension<AllMembers>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<MemberFilter>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = q.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let ns = visible_members_group(&mut tx, &actor, &id).await?;
    let search = q.query.unwrap_or_default();
    // CE User.search matches only a complete public address. Keep ordinary
    // name and username searches independent of email verification lookups.
    let email_match = if search.contains('@') {
        format!(" OR lower({})=lower($2)", member_email())
    } else {
        String::new()
    };
    let ids = super::members::user_ids(&uri);
    let filter = format!(
        "{} AND (strpos(lower(u.username),lower($2))>0
            OR strpos(lower(u.display_name),lower($2))>0{email_match})
            AND (cardinality($3::bigint[])=0 OR u.api_id=ANY($3))",
        member_from(all)
    );
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(ns.id)
        .bind(&search)
        .bind(&ids)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Member> = sqlx::query_as(&format!(
        "{} {filter} ORDER BY u.username LIMIT $4 OFFSET $5",
        member_select(all, 6)
    ))
    .bind(ns.id)
    .bind(search)
    .bind(&ids)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .bind(&actor)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let members = rows
        .into_iter()
        .map(|member| member.with_profile(&app))
        .collect();
    page.response(&app.origin, &uri, members, total as u64)
}
async fn member(
    State(app): State<App>,
    Extension(AllMembers(all)): Extension<AllMembers>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
) -> WebResult<Json<ListedMember>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let ns = visible_members_group(&mut tx, &actor, &id).await?;
    let member = member_row(&mut tx, ns.id, user, all, &actor).await?;
    Ok(Json(member.with_profile(&app)))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NewMember {
    #[serde(default, deserialize_with = "crate::membership::expiry")]
    expires_at: crate::membership::Expiry,
    user_id: Option<i64>,
    username: Option<String>,
    access_level: i32,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Level {
    #[serde(default, deserialize_with = "crate::membership::expiry")]
    expires_at: crate::membership::Expiry,
    access_level: i32,
}
pub(super) enum Change {
    Add(i32),
    Set(i32),
    Remove { skip_subresources: bool },
}
async fn membership(
    app: &App,
    headers: HeaderMap,
    id: String,
    user: i64,
    change: Change,
    expires_at: crate::membership::Expiry,
) -> WebResult<Option<ListedMember>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock(&mut tx).await?;
    let row = change_membership(&mut tx, &actor, &id, user, change, expires_at).await?;
    tx.commit().await.map_err(internal)?;
    Ok(row.map(|member| member.with_profile(app)))
}

pub(super) async fn invitation_group(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
) -> WebResult<i64> {
    let ns = lookup_from(conn, actor, id, true, READABLE).await?;
    require_owner(&ns)?;
    if ns.archived || ns.pending_deletion {
        return Err(issues::forbidden());
    }
    Ok(ns.id)
}

pub(super) async fn accept_invitation(
    conn: &mut PgConnection,
    actor: &str,
    id: i64,
    user: i64,
    level: i32,
    expires_at: crate::membership::Expiry,
) -> WebResult<()> {
    change_membership(
        conn,
        actor,
        &id.to_string(),
        user,
        Change::Add(level),
        expires_at,
    )
    .await
    .map(|_| ())
}

pub(super) async fn change_membership(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
    user: i64,
    change: Change,
    expires_at: crate::membership::Expiry,
) -> WebResult<Option<Member>> {
    let ns = lookup(conn, actor, id, true).await?;
    require_owner(&ns)?;
    // CE still permits an owner to edit or revoke an existing membership.
    if matches!(change, Change::Add(_)) && (ns.archived || ns.pending_deletion) {
        return Err(lifecycle::forbidden());
    }
    let username: String = sqlx::query_scalar("SELECT username FROM accounts WHERE api_id=$1")
        .bind(user)
        .fetch_optional(&mut *conn)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if let Change::Add(level) | Change::Set(level) = change
        && !matches!(level, 10 | 15 | 20 | 30 | 40 | 50)
    {
        return Err(bad_request(
            "Supported group levels are 10, 15, 20, 30, 40 and 50",
        ));
    }
    crate::membership::validate_expiry(conn, expires_at).await?;
    if let Change::Add(level) | Change::Set(level) = change
        && let Some(parent_id) = ns.parent_id
    {
        let (direct, higher_inherited): (bool, bool) = sqlx::query_as(
            "SELECT EXISTS(SELECT FROM group_members WHERE namespace_id=$1 AND username=$2 AND forge_membership_active(expires_at)),
                    EXISTS(SELECT FROM namespace_membership WHERE namespace_id=$3 AND actor=$2 AND access_level>$4)",
        )
        .bind(ns.id)
        .bind(&username)
        .bind(parent_id)
        .bind(level)
        .fetch_one(&mut *conn)
        .await
        .map_err(internal)?;
        if higher_inherited
            && matches!(
                (&change, direct),
                (Change::Add(_), false) | (Change::Set(_), true)
            )
        {
            return Err(bad_request(
                "Access level cannot be lower than inherited membership",
            ));
        }
    }
    let result = match change {
        Change::Add(level) => sqlx::query(
            "INSERT INTO group_members(namespace_id,username,access_level,expires_at) VALUES($1,$2,$3,$4)
             ON CONFLICT(namespace_id,username) DO UPDATE SET access_level=excluded.access_level,
             expires_at=excluded.expires_at WHERE NOT forge_membership_active(group_members.expires_at)",
        )
        .bind(ns.id).bind(&username).bind(level).bind(expires_at.flatten()).execute(&mut *conn).await,
        Change::Set(level) => sqlx::query(
            "UPDATE group_members SET access_level=$3,expires_at=CASE WHEN $4 THEN $5 ELSE expires_at END
             WHERE namespace_id=$1 AND username=$2 AND forge_membership_active(expires_at)",
        )
        .bind(ns.id).bind(&username).bind(level).bind(expires_at.is_some()).bind(expires_at.flatten()).execute(&mut *conn).await,
        Change::Remove { .. } => sqlx::query("DELETE FROM group_members WHERE namespace_id=$1 AND username=$2")
        .bind(ns.id).bind(&username).execute(&mut *conn).await,
    }.map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(if matches!(change, Change::Add(_)) {
            WebError(
                StatusCode::CONFLICT,
                "User is already a direct group member",
            )
        } else {
            WebError(StatusCode::NOT_FOUND, "404 Not found")
        });
    }
    if ns.parent_id.is_none() {
        let owns: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM group_members WHERE namespace_id=$1 AND access_level=50 AND expires_at IS NULL)",
        )
        .bind(ns.id)
        .fetch_one(&mut *conn)
        .await
        .map_err(internal)?;
        if !owns {
            return Err(bad_request(
                "A root group needs at least one owner without an expiration date",
            ));
        }
    }
    if matches!(
        change,
        Change::Remove {
            skip_subresources: false
        }
    ) {
        sqlx::query(
            "DELETE FROM group_members g USING namespaces n
             WHERE g.namespace_id=n.id AND g.username=$2 AND n.id<>$1 AND $1=ANY(n.traversal_ids)",
        )
        .bind(ns.id)
        .bind(&username)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
        sqlx::query(
            "DELETE FROM members m USING forge_projects p, namespaces n
             WHERE m.project_id=p.id AND p.namespace_id=n.id AND m.username=$2
             AND $1=ANY(n.traversal_ids)",
        )
        .bind(ns.id)
        .bind(&username)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
    }
    let row = if matches!(change, Change::Remove { .. }) {
        None
    } else {
        let row = sqlx::query_as(&format!(
            "{} FROM group_members g JOIN accounts u ON u.username=g.username
             WHERE g.namespace_id=$1 AND u.api_id=$2",
            member_select(false, 3),
        ))
        .bind(ns.id)
        .bind(user)
        .bind(actor)
        .fetch_one(&mut *conn)
        .await
        .map_err(internal)?;
        Some(row)
    };
    Ok(row)
}
async fn add_member(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    crate::v4::input::Input(input): crate::v4::input::Input<NewMember>,
) -> WebResult<(StatusCode, Json<ListedMember>)> {
    let user_id = match (input.user_id, input.username.as_deref()) {
        (Some(id), None) => id,
        (None, Some(name)) => {
            let actor = identify_v4(&app.db, &headers).await?;
            let mut conn = app.db.acquire().await.map_err(internal)?;
            require_owner(&lookup(&mut conn, &actor, &id, true).await?)?;
            sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1")
                .bind(name)
                .fetch_optional(&mut *conn)
                .await
                .map_err(internal)?
                .ok_or_else(missing)?
        }
        _ => return Err(bad_request("Provide one user_id or username")),
    };
    Ok((
        StatusCode::CREATED,
        Json(
            membership(
                &app,
                headers,
                id,
                user_id,
                Change::Add(input.access_level),
                input.expires_at,
            )
            .await?
            .ok_or_else(missing)?,
        ),
    ))
}
async fn change_member(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
    Json(input): Json<Level>,
) -> WebResult<Json<ListedMember>> {
    Ok(Json(
        membership(
            &app,
            headers,
            id,
            user,
            Change::Set(input.access_level),
            input.expires_at,
        )
        .await?
        .ok_or_else(missing)?,
    ))
}
#[derive(Deserialize)]
struct RemoveMember {
    #[serde(default, deserialize_with = "super::boolean")]
    skip_subresources: bool,
}

async fn remove_member(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, user)): Path<(String, i64)>,
    Query(input): Query<RemoveMember>,
) -> WebResult<StatusCode> {
    membership(
        &app,
        headers,
        id,
        user,
        Change::Remove {
            skip_subresources: input.skip_subresources,
        },
        None,
    )
    .await?;
    Ok(StatusCode::NO_CONTENT)
}
