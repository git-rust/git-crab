pub(in crate::v4) mod web;

use super::super::{Pagination, bad_request, groups};
use super::{FileRow, auth};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};
use std::{collections::HashMap, time::Duration};
use uuid::Uuid;

#[derive(Deserialize, Default)]
pub(super) struct Options {
    package_name: Option<String>,
    package_version: Option<String>,
    package_type: Option<String>,
    status: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
    #[serde(default)]
    include_versionless: bool,
    #[serde(default)]
    exclude_subgroups: bool,
    #[serde(flatten)]
    pagination: Pagination,
}
impl Options {
    fn column(&self, group: bool) -> WebResult<&'static str> {
        match self.order_by.as_deref().unwrap_or("created_at") {
            "created_at" => Ok("p.created_at"),
            "name" => Ok("p.name"),
            "version" => Ok("p.version"),
            "type" => Ok(
                "CASE p.package_type WHEN 'maven' THEN 1 WHEN 'npm' THEN 2 WHEN 'conan' THEN 3
                WHEN 'nuget' THEN 4 WHEN 'pypi' THEN 5 WHEN 'composer' THEN 6 WHEN 'generic' THEN 7
                WHEN 'helm' THEN 11 WHEN 'terraform_module' THEN 12 END",
            ),
            "project_path" if group => Ok("pr.owner || '/' || pr.name"),
            _ => Err(bad_request("Invalid package ordering")),
        }
    }

    fn validate_filters(&self) -> WebResult<()> {
        if self.status.as_deref().is_some_and(|status| {
            !matches!(
                status,
                "default"
                    | "hidden"
                    | "processing"
                    | "error"
                    | "pending_destruction"
                    | "deprecated"
            )
        }) || self.package_type.as_deref().is_some_and(|kind| {
            !matches!(
                kind,
                "generic"
                    | "maven"
                    | "npm"
                    | "conan"
                    | "nuget"
                    | "pypi"
                    | "composer"
                    | "golang"
                    | "debian"
                    | "rubygems"
                    | "helm"
                    | "terraform_module"
                    | "rpm"
                    | "ml_model"
                    | "cargo"
                    | "swift"
            )
        }) {
            return Err(bad_request("Invalid package type or status"));
        }
        Ok(())
    }

    fn direction(&self) -> WebResult<&'static str> {
        match self.sort.as_deref().unwrap_or("asc") {
            "asc" => Ok("ASC"),
            "desc" => Ok("DESC"),
            _ => Err(bad_request("Invalid sort order")),
        }
    }
}

#[derive(sqlx::FromRow)]
struct Package {
    id: i64,
    name: String,
    version: String,
    status: String,
    created_at: DateTime<Utc>,
    last_downloaded_at: Option<DateTime<Utc>>,
    creator_id: Option<i64>,
    latest_pipeline_id: Option<i64>,
    package_type: String,
    tags: Value,
    project_id: Uuid,
    project_api_id: i64,
    project_path: String,
    project_name: String,
}

impl Package {
    fn has_details(&self) -> bool {
        matches!(self.status.as_str(), "default" | "deprecated")
    }

    fn entity(&self, app: &App, can_delete: bool, group: bool) -> Value {
        let mut links = json!({});
        if self.has_details() {
            links["web_path"] = json!(format!("/{}/-/packages/{}", self.project_path, self.id));
        }
        if can_delete {
            links["delete_api_path"] = json!(format!(
                "{}api/v4/projects/{}/packages/{}",
                app.origin, self.project_api_id, self.id
            ));
        }
        let mut entity = json!({"id":self.id,"name":self.name,"version":(!self.version.is_empty()).then_some(&self.version),"package_type":self.package_type,"status":self.status,"_links":links,
            "created_at":self.created_at,"last_downloaded_at":self.last_downloaded_at,"creator_id":self.creator_id,"tags":self.tags});
        if self.package_type == "conan" {
            entity["conan_package_name"] = json!(self.name.split('/').next());
        }
        if group {
            entity["project_id"] = json!(self.project_api_id);
            entity["project_path"] = json!(self.project_path);
        }
        entity
    }
}

const FIELDS: &str = "p.id,p.name,p.version,p.status,p.created_at,p.last_downloaded_at,a.api_id AS creator_id,
    p.latest_pipeline_id,p.package_type,pr.id AS project_id,pr.api_id AS project_api_id,
    pr.owner || '/' || pr.name AS project_path,coalesce(pr.display_name,pr.name) AS project_name,
    coalesce((SELECT jsonb_agg(jsonb_build_object('id',t.id,'name',t.tag,'package_id',t.package_id,
               'project_id',pr.api_id,'created_at',t.created_at,'updated_at',t.updated_at) ORDER BY t.id)
              FROM npm_package_tags t WHERE t.package_id=p.id), '[]'::jsonb) AS tags";
const TABLES: &str = "FROM generic_packages p LEFT JOIN accounts a ON a.username=p.creator JOIN forge_projects pr ON pr.id=p.project_id";
const PROJECT: &str = "WHERE p.project_id=$1";
const DISPLAYABLE: &str = "p.status IN ('default','error','deprecated')";
const FILTER: &str =
    "AND CASE WHEN $2::text IS NULL THEN p.status IN ('default','error','deprecated') ELSE p.status=$2 END
     AND strpos(lower(p.name),lower($3))>0 AND ($4::text IS NULL OR p.version=$4)
     AND CASE WHEN $5::text IS NULL THEN p.package_type<>'terraform_module' ELSE p.package_type=$5 END
     AND ($6 OR p.version<>'')";

type PackagePipelines = HashMap<(Uuid, i64), Value>;

async fn pipelines(
    app: &App,
    tx: &mut PgConnection,
    actor: &str,
    targets: Vec<(Uuid, i64)>,
    allow_cross_project: bool,
) -> WebResult<PackagePipelines> {
    if targets.is_empty() {
        return Ok(HashMap::new());
    }
    let (projects, ids): (Vec<_>, Vec<_>) = targets.into_iter().unzip();
    let fields = super::super::pipelines::PIPELINE;
    // Reading the destination registry does not grant access to a source pipeline.
    let query = format!(
        "SELECT DISTINCT target.project_id,c.id,({fields})-'name',c.actor,a.api_id
         FROM unnest($2::uuid[],$3::bigint[]) AS target(project_id,pipeline_id)
         JOIN ci_pipelines c ON c.id=target.pipeline_id JOIN forge_projects p ON p.id=c.project_id
         JOIN accounts a ON a.username=c.actor WHERE c.project_id=target.project_id
         OR ($5 AND p.ready AND (
             SELECT count(*) FROM project_access reader
             WHERE reader.id IN (target.project_id,c.project_id) AND reader.actor=$4
             AND greatest(reader.direct_level,reader.group_level)>=$6
         )=2)"
    );
    let rows: Vec<(Uuid, i64, Value, String, i64)> = sqlx::query_as(&query)
        .bind(app.origin.as_str())
        .bind(projects)
        .bind(ids)
        .bind(actor)
        .bind(allow_cross_project)
        .bind(i32::from(Permission::Read.level()))
        .fetch_all(tx)
        .await
        .map_err(internal)?;
    Ok(rows
        .into_iter()
        .map(|(project, id, mut entity, actor, aid)| {
            let mut user = super::super::profiles::basic(app, aid, &actor);
            user["public_email"] = Value::Null;
            entity["user"] = user;
            ((project, id), entity)
        })
        .collect())
}

async fn project_pipelines(
    app: &App,
    access: &mut auth::Grant,
    ids: impl IntoIterator<Item = i64>,
) -> WebResult<PackagePipelines> {
    if access.role.is_none() {
        return Ok(HashMap::new());
    }
    let targets = ids.into_iter().map(|id| (access.project.id, id)).collect();
    pipelines(
        app,
        &mut access.tx,
        &access.actor,
        targets,
        access.pipeline_id.is_none(),
    )
    .await
}

fn find_pipeline<'a>(package: &Package, available: &'a PackagePipelines) -> Option<&'a Value> {
    package
        .latest_pipeline_id
        .and_then(|id| available.get(&(package.project_id, id)))
}

fn attach_pipeline(entity: &mut Value, package: &Package, available: &PackagePipelines) {
    if let Some(pipeline) = find_pipeline(package, available) {
        entity["pipeline"] = pipeline.clone();
        entity["pipelines"] = json!([]);
    }
}

pub(super) async fn list(
    State(app): State<App>,
    Path(id): Path<String>,
    Query(q): Query<Options>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let page = q.pagination.validate()?;
    let catalog = project_rows(
        &app,
        &headers,
        &id,
        &q,
        i64::from(page.size),
        page.offset() as i64,
    )
    .await?;
    page.response(
        &app.origin,
        &uri,
        catalog.items(&app, false),
        catalog.total as u64,
    )
}

async fn project_rows(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    q: &Options,
    limit: i64,
    offset: i64,
) -> WebResult<Catalog> {
    let mut access = auth::grant(app, headers, id, Permission::Read).await?;
    let column = q.column(false)?;
    q.validate_filters()?;
    let direction = q.direction()?;
    let name = q.package_name.as_deref().unwrap_or("");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {TABLES} {PROJECT} {FILTER}"))
        .bind(access.project.id)
        .bind(&q.status)
        .bind(name)
        .bind(&q.package_version)
        .bind(&q.package_type)
        .bind(q.include_versionless)
        .fetch_one(&mut *access.tx)
        .await
        .map_err(internal)?;
    let rows:Vec<Package>=sqlx::query_as(&format!("SELECT {FIELDS} {TABLES} {PROJECT} {FILTER} ORDER BY {column} {direction},p.id {direction} LIMIT $7 OFFSET $8"))
        .bind(access.project.id).bind(&q.status).bind(name).bind(&q.package_version).bind(&q.package_type).bind(q.include_versionless)
        .bind(limit).bind(offset).fetch_all(&mut *access.tx).await.map_err(internal)?;
    let available = project_pipelines(
        app,
        &mut access,
        rows.iter().filter_map(|row| row.latest_pipeline_id),
    )
    .await?;
    let access_level = access.role.map(|role| i32::from(role.level()));
    let rows = rows
        .into_iter()
        .map(|package| GroupPackage {
            package,
            access_level,
        })
        .collect();
    access.tx.commit().await.map_err(internal)?;
    Ok(Catalog {
        rows,
        available,
        total,
    })
}

struct Catalog {
    rows: Vec<GroupPackage>,
    available: PackagePipelines,
    total: i64,
}

impl Catalog {
    fn items(&self, app: &App, group: bool) -> Vec<Value> {
        self.rows
            .iter()
            .map(|row| {
                let mut entity = row.package.entity(app, row.can_delete(), group);
                attach_pipeline(&mut entity, &row.package, &self.available);
                entity
            })
            .collect()
    }
}

impl GroupPackage {
    fn can_delete(&self) -> bool {
        self.access_level
            .is_some_and(|level| level >= i32::from(Permission::Maintain.level()))
    }
}

#[derive(sqlx::FromRow)]
struct GroupPackage {
    #[sqlx(flatten)]
    package: Package,
    access_level: Option<i32>,
}

const GROUP: &str = "JOIN namespaces ns ON ns.id=pr.namespace_id
    LEFT JOIN project_access pa ON pa.id=pr.id AND pa.actor=$7
    WHERE $1::bigint=ANY(ns.traversal_ids) AND (NOT $8 OR ns.id=$1) AND pr.ready
      AND pr.packages_enabled AND pr.package_registry_level<>'disabled'
      AND (pr.visibility='public' OR (pr.visibility='internal' AND forge_can_read_internal($7))
        OR greatest(pa.direct_level,pa.group_level)>=$9)
      AND forge_repository_code_readable(pr.id,$7)";

pub(super) async fn group_list(
    State(app): State<App>,
    Path(id): Path<String>,
    Query(q): Query<Options>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let page = q.pagination.validate()?;
    let catalog = group_rows(
        &app,
        &headers,
        &id,
        &q,
        i64::from(page.size),
        page.offset() as i64,
    )
    .await?;
    page.response(
        &app.origin,
        &uri,
        catalog.items(&app, true),
        catalog.total as u64,
    )
}

async fn group_rows(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    q: &Options,
    limit: i64,
    offset: i64,
) -> WebResult<Catalog> {
    let who = if headers.contains_key("authorization") || headers.contains_key("private-token") {
        Some(crate::access::authenticated_v4(&app.db, headers).await?)
    } else {
        None
    };
    let actor = who.as_ref().map_or("", |(actor, _)| actor.as_str());
    let column = q.column(true)?;
    let direction = q.direction()?;
    q.validate_filters()?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    if let Some((actor, digest)) = who.as_ref() {
        crate::access::lock_token(&mut tx, actor, digest).await?;
    }
    let namespace: i64 = sqlx::query_scalar(
        "SELECT n.id FROM namespaces n WHERE n.kind='group' AND (n.id=$2 OR n.full_path=$3)
         AND (n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1))
           OR EXISTS(SELECT FROM namespace_access a WHERE a.namespace_id=n.id AND a.actor=$1))",
    )
    .bind(actor)
    .bind(id.parse::<i64>().ok())
    .bind(id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let name = q.package_name.as_deref().unwrap_or("");
    let read = i32::from(Permission::Read.level());
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {TABLES} {GROUP} {FILTER}"))
        .bind(namespace)
        .bind(&q.status)
        .bind(name)
        .bind(&q.package_version)
        .bind(&q.package_type)
        .bind(q.include_versionless)
        .bind(actor)
        .bind(q.exclude_subgroups)
        .bind(read)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let tie = if q.order_by.as_deref() == Some("project_path") {
        "DESC"
    } else {
        direction
    };
    let rows: Vec<GroupPackage> = sqlx::query_as(&format!(
        "SELECT {FIELDS},greatest(pa.direct_level,pa.group_level) AS access_level {TABLES} {GROUP} {FILTER}
         ORDER BY {column} {direction},p.id {tie} LIMIT $10 OFFSET $11",
    ))
    .bind(namespace).bind(&q.status).bind(name).bind(&q.package_version).bind(&q.package_type).bind(q.include_versionless)
    .bind(actor).bind(q.exclude_subgroups).bind(read).bind(limit).bind(offset)
    .fetch_all(&mut *tx).await.map_err(internal)?;
    let targets = rows
        .iter()
        .filter(|row| row.access_level.is_some_and(|level| level >= read))
        .filter_map(|row| {
            row.package
                .latest_pipeline_id
                .map(|id| (row.package.project_id, id))
        })
        .collect();
    let available = pipelines(app, &mut tx, actor, targets, true).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Catalog {
        rows,
        available,
        total,
    })
}

async fn package(access: &mut auth::Grant, id: i64, lock: bool) -> WebResult<Package> {
    let locking = if lock { "FOR UPDATE OF p" } else { "" };
    sqlx::query_as(&format!(
        "SELECT {FIELDS} {TABLES} {PROJECT} AND p.id=$2 AND {DISPLAYABLE} {locking}"
    ))
    .bind(access.project.id)
    .bind(id)
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn detailed_package(access: &mut auth::Grant, id: i64) -> WebResult<Package> {
    let row = package(access, id, false).await?;
    row.has_details().then_some(row).ok_or_else(missing)
}

pub(super) async fn detail(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let mut access = auth::grant(&app, &headers, &project, Permission::Read).await?;
    let row = detailed_package(&mut access, id).await?;
    let versions: Vec<Package> = sqlx::query_as(&format!(
        "SELECT {FIELDS} {TABLES} {PROJECT} AND p.name=$2 AND p.id<>$3 AND p.package_type=$4
            AND {DISPLAYABLE} ORDER BY p.version,p.id"
    ))
    .bind(access.project.id)
    .bind(&row.name)
    .bind(id)
    .bind(&row.package_type)
    .fetch_all(&mut *access.tx)
    .await
    .map_err(internal)?;
    let can_delete = access.role.is_some_and(|role| role >= Permission::Maintain);
    let mut entity = row.entity(&app, can_delete, false);
    let ids = versions
        .iter()
        .filter_map(|v| v.latest_pipeline_id)
        .chain(row.latest_pipeline_id);
    let available = project_pipelines(&app, &mut access, ids).await?;
    attach_pipeline(&mut entity, &row, &available);
    entity["versions"] = Value::Array(
        versions
            .into_iter()
            .map(|row| {
                let mut version = json!({"id":row.id,"version":row.version,"created_at":row.created_at,"tags":row.tags});
                if let Some(pipeline) = find_pipeline(&row, &available) {
                    version["pipeline"] = pipeline.clone();
                }
                version
            })
            .collect(),
    );
    access.tx.commit().await.map_err(internal)?;
    Ok(Json(entity))
}

pub(super) async fn files(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    Query(q): Query<Options>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut access = auth::grant(&app, &headers, &project, Permission::Read).await?;
    let package = package(&mut access, id, false).await?;
    let column = match q.order_by.as_deref().unwrap_or("id") {
        "id" => "id",
        "created_at" => "created_at",
        "file_name" => "path",
        _ => return Err(bad_request("Invalid package file ordering")),
    };
    let direction = q.direction()?;
    let page = q.pagination.validate()?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL",
    )
            .bind(id)
            .fetch_one(&mut *access.tx)
            .await
            .map_err(internal)?;
    let rows:Vec<FileRow>=sqlx::query_as(&format!("SELECT id,package_id,path,pipeline_id,created_at,octet_length(data) AS size,sha256,sha1,metadata->>'md5' AS md5 FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL ORDER BY {column} {direction},id {direction} LIMIT $2 OFFSET $3"))
        .bind(id).bind(i64::from(page.size)).bind(page.offset() as i64).fetch_all(&mut *access.tx).await.map_err(internal)?;
    let available =
        project_pipelines(&app, &mut access, rows.iter().filter_map(|r| r.pipeline_id)).await?;
    let items = rows
        .iter()
        .map(|row| {
            let mut entity = row.json();
            if package.package_type != "generic" {
                entity["file_name"] = json!(row.path);
            }
            if let Some(pipe) = row
                .pipeline_id
                .and_then(|id| available.get(&(package.project_id, id)))
            {
                entity["pipelines"] = json!([pipe]);
            }
            entity
        })
        .collect();
    access.tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, items, total as u64)
}

pub(super) async fn delete(
    State(app): State<App>,
    Path((project, id)): Path<(String, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let mut access = auth::grant(&app, &headers, &project, Permission::Maintain).await?;
    let package = package(&mut access, id, true).await?;
    super::protection::check_delete(&app, &mut access, &package.package_type, &package.name)
        .await?;
    mark_deleted(&mut access, id).await?;
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn mark_deleted(access: &mut auth::Grant, id: i64) -> WebResult<()> {
    let updated = sqlx::query("UPDATE generic_packages SET status='pending_destruction',pending_delete_at=forge_package_cleanup_at() WHERE id=$1 AND project_id=$2")
        .bind(id).bind(access.project.id)
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    if updated.rows_affected() != 1 {
        return Err(missing());
    }
    sqlx::query("UPDATE generic_package_files SET pending_delete_at=forge_package_cleanup_at() WHERE package_id=$1 AND pending_delete_at IS NULL")
        .bind(id).execute(&mut *access.tx).await.map_err(internal)?;
    sqlx::query("DELETE FROM npm_package_tags WHERE package_id=$1")
        .bind(id)
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    Ok(())
}

pub(super) async fn delete_file(
    State(app): State<App>,
    Path((project, id, file)): Path<(String, i64, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let mut access = auth::grant(&app, &headers, &project, Permission::Maintain).await?;
    remove_file(&app, &mut access, id, file).await?;
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn remove_file(app: &App, access: &mut auth::Grant, id: i64, file: i64) -> WebResult<()> {
    let package = package(access, id, true).await?;
    super::protection::check_delete(app, access, &package.package_type, &package.name).await?;
    let result = sqlx::query("UPDATE generic_package_files SET pending_delete_at=forge_package_cleanup_at() WHERE package_id=$1 AND id=$2 AND pending_delete_at IS NULL")
        .bind(id).bind(file).execute(&mut *access.tx).await.map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    Ok(())
}

async fn cleanup(db: &PgPool) -> Result<(), sqlx::Error> {
    let mut tx = db.begin().await?;
    sqlx::query(
        "DELETE FROM generic_packages WHERE id IN (
            SELECT id FROM generic_packages WHERE pending_delete_at<=statement_timestamp()
            ORDER BY pending_delete_at,id LIMIT 100 FOR UPDATE SKIP LOCKED
         )",
    )
    .execute(&mut *tx)
    .await?;
    // Lock the package before removing its last file so a publication can neither
    // attach a new file to a removed package nor lose a live version to cleanup.
    let affected: Vec<i64> = sqlx::query_scalar(
        "WITH due AS MATERIALIZED (
             SELECT f.id FROM generic_package_files f JOIN generic_packages p ON p.id=f.package_id
             WHERE p.pending_delete_at IS NULL AND f.pending_delete_at<=statement_timestamp()
             ORDER BY f.pending_delete_at,f.id LIMIT 100 FOR UPDATE OF p,f SKIP LOCKED
         ) DELETE FROM generic_package_files f USING due WHERE f.id=due.id RETURNING f.package_id",
    )
    .fetch_all(&mut *tx)
    .await?;
    if !affected.is_empty() {
        sqlx::query(
            "DELETE FROM generic_packages p WHERE id=ANY($1)
              AND NOT EXISTS(SELECT FROM generic_package_files f WHERE f.package_id=p.id)",
        )
        .bind(affected)
        .execute(&mut *tx)
        .await?;
    }
    tx.commit().await
}

pub(crate) async fn cleanup_worker(app: App) {
    loop {
        if let Err(error) = app
            .probe
            .workers
            .package_cleanup
            .observe(cleanup(&app.db).await)
        {
            eprintln!("package registry cleanup: {error}");
        }
        tokio::time::sleep(Duration::from_secs(60)).await;
    }
}
