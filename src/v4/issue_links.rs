use super::visible_issue::{FIELDS, VISIBLE, Visible};
use super::{bad_request, groups, input::Input, issues};
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal, missing},
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{project}/issues/{iid}/links",
            get(list).post(create),
        )
        .route(
            "/projects/{project}/issues/{iid}/links/{link}",
            get(detail).delete(remove),
        )
}

async fn locate(conn: &mut PgConnection, actor: &str, project: &str, iid: i64) -> WebResult<i64> {
    let numeric = project.parse::<i64>().ok();
    let (owner, name) = project.rsplit_once('/').unwrap_or(("", ""));
    sqlx::query_scalar(
        "SELECT i.id FROM forge_readable_projects($1) p
        CROSS JOIN LATERAL forge_readable_issues($1,p.id) i
        WHERE (p.api_id=$2 OR p.id=forge_project_for_route($3,$4)) AND i.iid=$5",
    )
    .bind(actor)
    .bind(numeric)
    .bind(owner)
    .bind(name)
    .bind(iid)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn visible(conn: &mut PgConnection, actor: &str, id: i64) -> WebResult<Visible> {
    sqlx::query_as(&format!(
        "SELECT {FIELDS} FROM forge_issues raw {VISIBLE} WHERE raw.id=$2"
    ))
    .bind(actor)
    .bind(id)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

#[derive(sqlx::FromRow)]
struct Linked {
    #[sqlx(flatten)]
    visible: Visible,
    link: i64,
    linked_at: DateTime<Utc>,
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid)): Path<(String, i64)>,
) -> WebResult<Json<Vec<Value>>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let id = locate(&mut tx, &actor, &project, iid).await?;
    let related: Vec<Linked> = sqlx::query_as(&format!("SELECT {FIELDS}, l.id AS link, l.created_at AS linked_at
        FROM issue_links l JOIN forge_issues raw ON raw.id=CASE WHEN l.source_id=$2 THEN l.target_id ELSE l.source_id END
        {VISIBLE} WHERE l.source_id=$2 OR l.target_id=$2 ORDER BY l.created_at,l.id"))
        .bind(&actor).bind(id).fetch_all(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(
        related
            .into_iter()
            .map(|row| {
                let mut issue = row.visible.json(&app);
                issue["issue_link_id"] = json!(row.link);
                issue["link_type"] = json!("relates_to");
                issue["link_created_at"] = json!(row.linked_at);
                issue["link_updated_at"] = json!(row.linked_at);
                issue
            })
            .collect(),
    ))
}

#[derive(sqlx::FromRow)]
struct Link {
    id: i64,
    source_id: i64,
    target_id: i64,
}
impl Link {
    async fn for_issue(conn: &mut PgConnection, id: i64, issue: i64) -> WebResult<Self> {
        sqlx::query_as("SELECT * FROM issue_links WHERE id=$1 AND (source_id=$2 OR target_id=$2)")
            .bind(id)
            .bind(issue)
            .fetch_optional(conn)
            .await
            .map_err(internal)?
            .ok_or_else(missing)
    }
    fn json(&self, app: &App, source: &Visible, target: &Visible) -> Value {
        json!({"id":self.id,"source_issue":source.json(app),"target_issue":target.json(app),"link_type":"relates_to"})
    }
}
async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, link)): Path<(String, i64, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let issue = locate(&mut tx, &actor, &project, iid).await?;
    let link = Link::for_issue(&mut tx, link, issue).await?;
    let source = visible(&mut tx, &actor, link.source_id).await?;
    let target = visible(&mut tx, &actor, link.target_id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(link.json(&app, &source, &target)))
}

#[derive(Deserialize)]
#[serde(untagged)]
enum ApiId {
    Integer(i64),
    Text(String),
}
impl ApiId {
    fn project(self) -> String {
        match self {
            Self::Integer(id) => id.to_string(),
            Self::Text(path) => path,
        }
    }
    fn iid(self) -> WebResult<i64> {
        match self {
            Self::Integer(id) => Ok(id),
            Self::Text(id) => id
                .parse()
                .map_err(|_| bad_request("Invalid target issue IID")),
        }
    }
}
#[derive(Deserialize)]
struct NewLink {
    target_project_id: ApiId,
    target_issue_iid: ApiId,
    link_type: Option<String>,
}

async fn lock_endpoints(tx: &mut Transaction<'_, Postgres>, ids: &[i64]) -> WebResult<()> {
    // Use one order for A->B and B->A, including links between projects.
    sqlx::query(
        "SELECT p.id FROM forge_projects p WHERE p.id IN (SELECT project_id FROM forge_issues WHERE id=ANY($1))
        ORDER BY p.id FOR SHARE",
    )
    .bind(ids)
    .fetch_all(&mut **tx)
    .await
    .map_err(internal)?;
    sqlx::query("SELECT id FROM issues WHERE id=ANY($1) ORDER BY id FOR UPDATE")
        .bind(ids)
        .fetch_all(&mut **tx)
        .await
        .map_err(internal)?;
    Ok(())
}
async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid)): Path<(String, i64)>,
    Input(body): Input<NewLink>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    if body.link_type.as_deref().is_some_and(|t| t != "relates_to") {
        return Err(bad_request("Invalid link type"));
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let source_id = locate(&mut tx, &actor, &project, iid).await?;
    let target_id = locate(
        &mut tx,
        &actor,
        &body.target_project_id.project(),
        body.target_issue_iid.iid()?,
    )
    .await?;
    if source_id == target_id {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "An issue cannot be related to itself",
        ));
    }
    let ids = [source_id, target_id];
    lock_endpoints(&mut tx, &ids).await?;
    let source = visible(&mut tx, &actor, source_id).await?;
    let target = visible(&mut tx, &actor, target_id).await?;
    let existing: bool = sqlx::query_scalar("SELECT EXISTS(SELECT FROM issue_links WHERE
        least(source_id,target_id)=least($1::bigint,$2::bigint) AND greatest(source_id,target_id)=greatest($1,$2))")
        .bind(source_id).bind(target_id).fetch_one(&mut *tx).await.map_err(internal)?;
    if existing {
        return Err(WebError(StatusCode::CONFLICT, "Issue(s) already assigned"));
    }
    if !source.linkable || !target.linkable {
        return Err(issues::forbidden());
    }
    let full: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT x FROM unnest($1::bigint[]) x
        WHERE (SELECT count(*) FROM issue_links WHERE source_id=x OR target_id=x)>=100)",
    )
    .bind(&ids[..])
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if full {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Maximum number of linked issues reached",
        ));
    }
    let link: Link =
        sqlx::query_as("INSERT INTO issue_links(source_id,target_id) VALUES($1,$2) RETURNING *")
            .bind(source_id)
            .bind(target_id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(link.json(&app, &source, &target))).into_response())
}

async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path((project, iid, id)): Path<(String, i64, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let issue = locate(&mut tx, &actor, &project, iid).await?;
    let link = Link::for_issue(&mut tx, id, issue).await?;
    lock_endpoints(&mut tx, &[link.source_id, link.target_id]).await?;
    let source = visible(&mut tx, &actor, link.source_id).await?;
    let target = visible(&mut tx, &actor, link.target_id).await?;
    if !source.linkable || !target.linkable {
        return Err(missing());
    }
    let deleted = sqlx::query("DELETE FROM issue_links WHERE id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if deleted.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(Json(link.json(&app, &source, &target)))
}
