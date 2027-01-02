use super::{Pagination, READABLE_PROJECTS, bad_request, groups, input::Input, issues};
use crate::{
    App,
    access::{self, Permission, WebResult, internal, missing},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::{delete, get},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use uuid::Uuid;

mod credential;
pub(super) use credential::{JobCredential, job_token_query};

const LINK_LIMIT: i64 = 200;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/job_token_scope",
            get(settings).patch(update),
        )
        .route(
            "/projects/{id}/job_token_scope/allowlist",
            get(list).post(add),
        )
        .route(
            "/projects/{id}/job_token_scope/allowlist/{job_project}",
            delete(remove),
        )
        .route(
            "/projects/{id}/job_token_scope/groups_allowlist",
            get(group_links::list).post(group_links::add),
        )
        .route(
            "/projects/{id}/job_token_scope/groups_allowlist/{group}",
            delete(group_links::remove),
        )
}

struct Scope {
    project: Uuid,
    api_id: i64,
    actor: String,
    tx: Transaction<'static, Postgres>,
}

impl Scope {
    async fn manage(app: &App, headers: &HeaderMap, id: &str, write: bool) -> WebResult<Self> {
        let (actor, digest) = access::authenticated_v4(&app.db, headers).await?;
        let mut tx = app.db.begin().await.map_err(internal)?;
        groups::lock_shared(&mut tx).await?;
        let project = super::find_from_connection(&mut *tx, &actor, id, READABLE_PROJECTS).await?;
        let permission = Permission::from_role(&project.role)?;
        if permission < Permission::Maintain {
            return Err(issues::forbidden());
        }
        // Take the same project lock used to read inbound policy during a download.
        // Acquire the stronger write lock up front so concurrent editors cannot deadlock
        // while upgrading shared locks on the same project.
        let query = if write {
            "SELECT id FROM forge_projects WHERE id=$1 AND ready FOR NO KEY UPDATE"
        } else {
            "SELECT id FROM forge_projects WHERE id=$1 AND ready FOR SHARE"
        };
        sqlx::query_scalar::<_, Uuid>(query)
            .bind(project.id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        if crate::push_access::lock_membership(&mut tx, project.id, &actor, permission).await?
            < Permission::Maintain
        {
            return Err(issues::forbidden());
        }
        access::lock_token(&mut tx, &actor, &digest).await?;
        if write {
            super::lifecycle::writable(&mut tx, project.id).await?;
        }
        Ok(Self {
            project: project.id,
            api_id: project.api_id,
            actor,
            tx,
        })
    }

    async fn target(&mut self, api_id: i64) -> WebResult<(Uuid, bool)> {
        sqlx::query_as(
            "SELECT p.id,(p.visibility='public' OR a.id IS NOT NULL)
             FROM forge_projects p LEFT JOIN project_access a ON a.id=p.id AND a.actor=$2
             WHERE p.api_id=$1 AND p.ready",
        )
        .bind(api_id)
        .bind(&self.actor)
        .fetch_optional(&mut *self.tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)
    }
}

async fn settings(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let scope = Scope::manage(&app, &headers, &id, false).await?;
    scope.tx.commit().await.map_err(internal)?;
    Ok(Json(
        json!({"inbound_enabled": true, "outbound_enabled": false}),
    ))
}

#[derive(Deserialize)]
struct Settings {
    #[serde(deserialize_with = "super::boolean")]
    enabled: bool,
}

async fn update(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    Input(settings): Input<Settings>,
) -> WebResult<StatusCode> {
    let scope = Scope::manage(&app, &headers, &id, false).await?;
    if !settings.enabled {
        return Err(bad_request(
            "The instance enforces the inbound job token allowlist",
        ));
    }
    scope.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn list(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    headers: HeaderMap,
    Query(page): Query<Pagination>,
) -> WebResult<Response> {
    let page = page.validate()?;
    let mut scope = Scope::manage(&app, &headers, &id, false).await?;
    let filter = "WHERE p.id=$1 OR EXISTS (
        SELECT FROM ci_job_token_project_allowlist a WHERE a.destination_id=$1 AND a.job_project_id=p.id
    )";
    let count: i64 = sqlx::query_scalar(&format!("SELECT count(*) FROM forge_projects p {filter}"))
        .bind(scope.project)
        .fetch_one(&mut *scope.tx)
        .await
        .map_err(internal)?;
    let query = format!(
        "SELECT jsonb_build_object(
            'id',p.api_id,'name',coalesce(p.display_name,p.name),'path',p.name,
            'path_with_namespace',p.owner||'/'||p.name,'description',p.description,
            'name_with_namespace',(SELECT string_agg(ancestor.name,' / ' ORDER BY entry.ordinality)
                FROM unnest(n.traversal_ids) WITH ORDINALITY entry(id,ordinality)
                JOIN namespaces ancestor ON ancestor.id=entry.id)||' / '||coalesce(p.display_name,p.name),
            'created_at',p.created_at,'last_activity_at',p.last_activity_at,
            'tag_list',p.topics,'topics',p.topics,'visibility',p.visibility,'avatar_url',NULL,
            'star_count',(SELECT count(*) FROM project_stars WHERE project_id=p.id),
            'web_url',$4||p.owner||'/'||p.name,'http_url_to_repo',$4||p.owner||'/'||p.name||'.git',
            'ssh_url_to_repo',$6::text||p.owner||'/'||p.name||'.git',
            'namespace',jsonb_build_object('id',n.id,'kind',n.kind,'name',n.name,'path',n.path,
                'parent_id',n.parent_id,'full_path',n.full_path,'avatar_url',NULL)
         ) || CASE WHEN p.visibility='public' OR access.id IS NOT NULL
             THEN jsonb_build_object('default_branch',p.default_branch) ELSE '{{}}'::jsonb END
         FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
         LEFT JOIN project_access access ON access.id=p.id AND access.actor=$5
         {filter} ORDER BY (p.id=$1) DESC,p.api_id LIMIT $2 OFFSET $3"
    );
    let ssh = app.ssh_info.as_ref().and_then(|info| {
        app.origin
            .host_str()
            .map(|host| format!("ssh://git@{host}:{}/", info.port))
    });
    let rows: Vec<Value> = sqlx::query_scalar(&query)
        .bind(scope.project)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .bind(app.origin.as_str())
        .bind(&scope.actor)
        .bind(ssh)
        .fetch_all(&mut *scope.tx)
        .await
        .map_err(internal)?;
    scope.tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, count as u64)
}

#[derive(Deserialize)]
struct NewLink {
    target_project_id: i64,
}

async fn add(
    State(app): State<App>,
    Path(id): Path<i64>,
    headers: HeaderMap,
    Input(link): Input<NewLink>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let mut scope = Scope::manage(&app, &headers, &id.to_string(), true).await?;
    let (job_project, readable) = scope.target(link.target_project_id).await?;
    if !readable {
        return Err(bad_request("The target project is not accessible"));
    }
    let links: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM ci_job_token_project_allowlist WHERE destination_id=$1",
    )
    .bind(scope.project)
    .fetch_one(&mut *scope.tx)
    .await
    .map_err(internal)?;
    if links >= LINK_LIMIT {
        return Err(bad_request(
            "The project job token allowlist has reached its limit",
        ));
    }
    let inserted = sqlx::query(
        "INSERT INTO ci_job_token_project_allowlist(destination_id,job_project_id)
         VALUES($1,$2) ON CONFLICT DO NOTHING",
    )
    .bind(scope.project)
    .bind(job_project)
    .execute(&mut *scope.tx)
    .await
    .map_err(internal)?;
    if inserted.rows_affected() == 0 {
        return Err(bad_request(
            "This project is already in the job token allowlist.",
        ));
    }
    scope.tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(json!({
            "source_project_id": scope.api_id, "target_project_id": link.target_project_id,
        })),
    ))
}

async fn remove(
    State(app): State<App>,
    Path((id, job_project)): Path<(i64, i64)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let mut scope = Scope::manage(&app, &headers, &id.to_string(), true).await?;
    let (job_project, _) = scope.target(job_project).await?;
    if job_project == scope.project {
        return Err(bad_request(
            "Source project cannot be removed from the job token scope",
        ));
    }
    let removed = sqlx::query(
        "DELETE FROM ci_job_token_project_allowlist WHERE destination_id=$1 AND job_project_id=$2",
    )
    .bind(scope.project)
    .bind(job_project)
    .execute(&mut *scope.tx)
    .await
    .map_err(internal)?;
    if removed.rows_affected() == 0 {
        return Err(bad_request("Target project is not in the job token scope"));
    }
    scope.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn require_link(
    conn: &mut PgConnection,
    destination: Uuid,
    job_project: Uuid,
) -> WebResult<()> {
    let allowed: bool = sqlx::query_scalar(
        "SELECT EXISTS (
            SELECT FROM ci_job_token_project_allowlist
            WHERE destination_id=$1 AND job_project_id=$2 FOR SHARE
         ) OR EXISTS (
            SELECT FROM forge_projects job
            JOIN namespaces n ON n.id=job.namespace_id AND n.kind='group'
            JOIN ci_job_token_group_allowlist a ON a.group_id=ANY(n.traversal_ids)
            WHERE job.id=$2 AND job.ready AND a.destination_id=$1 FOR SHARE OF a
         )",
    )
    .bind(destination)
    .bind(job_project)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    allowed.then_some(()).ok_or_else(missing)
}
mod group_links;
