use super::{
    Pagination, bad_request, groups,
    input::Input,
    issues::{forbidden, snapshot, validate_text},
    labels, milestones,
};
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, identify_v4, internal, lock_token, missing},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

#[derive(Clone, Copy)]
pub(super) enum Scope {
    Project(Uuid),
    Group(i64),
}

impl Scope {
    pub(super) fn project(self) -> Option<Uuid> {
        match self {
            Self::Project(id) => Some(id),
            Self::Group(_) => None,
        }
    }

    pub(super) fn group(self) -> Option<i64> {
        match self {
            Self::Project(_) => None,
            Self::Group(id) => Some(id),
        }
    }
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/labels/{label}/promote",
            axum::routing::put(promote_label),
        )
        .route(
            "/groups/{id}/labels",
            get(group_labels)
                .post(create_label)
                .put(update_collection)
                .delete(delete_collection),
        )
        .route(
            "/groups/{id}/labels/{label}",
            get(get_label).put(update_label).delete(delete_label),
        )
        .route(
            "/groups/{id}/milestones/{num}/merge_requests",
            get(super::merge_requests::group_milestone),
        )
        .route(
            "/groups/{id}/milestones",
            get(group_milestones).post(create_milestone),
        )
        .route(
            "/groups/{id}/milestones/{milestone}",
            get(get_milestone)
                .put(update_milestone)
                .delete(delete_milestone),
        )
}

pub(super) async fn writer(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    minimum: i32,
) -> WebResult<(groups::Namespace, Transaction<'static, Postgres>)> {
    let (group, tx, _) = writer_for(app, headers, id, minimum, forbidden()).await?;
    Ok((group, tx))
}

async fn writer_for(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    minimum: i32,
    denied: WebError,
) -> WebResult<(groups::Namespace, Transaction<'static, Postgres>, String)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let group = groups::planning(&mut tx, &actor, id).await?;
    if group.access_level < minimum || group.archived {
        return Err(denied);
    }
    sqlx::query("SELECT id FROM namespaces WHERE id=$1 FOR NO KEY UPDATE")
        .bind(group.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    lock_token(&mut tx, &actor, &token).await?;
    Ok((group, tx, actor))
}

// Promotion changes the owner of the record. Check the parent group's
// planning role independently of any project-only access.
pub(super) async fn promotion(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(super::Project, Transaction<'static, Postgres>)> {
    let (actor, token) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let project =
        super::find_from_connection(&mut *tx, &actor, id, super::PROJECT_MEMBERSHIP).await?;
    if project.namespace_kind != "group" {
        return Err(bad_request("Project does not belong to a group"));
    }
    if project.group_level.unwrap_or_default() < 15 {
        return Err(forbidden());
    }
    let group = groups::planning(&mut tx, &actor, &project.namespace_id.to_string()).await?;
    if group.access_level < 15 || group.archived || group.pending_deletion {
        return Err(forbidden());
    }
    labels::lock(&mut tx, project.id).await?;
    super::lifecycle::writable(&mut tx, project.id).await?;
    lock_token(&mut tx, &actor, &token).await?;
    Ok((project, tx))
}

pub(super) async fn promote_label(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
) -> WebResult<Json<Value>> {
    let (project, mut tx) = promotion(&app, &headers, &id).await?;
    // Keep the label ID and existing issue, merge request and board associations.
    let row: Label = sqlx::query_as(
        "UPDATE project_labels SET project_id=NULL,group_id=$4
         WHERE project_id=$1 AND id=(SELECT id FROM project_labels
           WHERE project_id=$1 AND (id=$2 OR name=$3) ORDER BY (id=$2) DESC NULLS LAST,id LIMIT 1)
         RETURNING id,name,color,description,archived,false AS subscribed",
    )
    .bind(project.id)
    .bind(key.parse::<i64>().ok())
    .bind(key)
    .bind(project.namespace_id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(labels::db_error)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.json()))
}

#[derive(Deserialize)]
struct Filter {
    #[serde(flatten)]
    paging: Pagination,
    search: Option<String>,
    title: Option<String>,
    iid: Option<i64>,
    state: Option<String>,
    archived: Option<bool>,
    #[serde(default = "ancestors_default", deserialize_with = "super::boolean")]
    include_ancestor_groups: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    include_ancestors: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    include_descendants: bool,
}

fn ancestors_default() -> bool {
    true
}

#[derive(sqlx::FromRow)]
struct Label {
    id: i64,
    name: String,
    color: String,
    description: String,
    archived: bool,
    subscribed: bool,
}

impl Label {
    fn json(self) -> Value {
        json!({
            "id":self.id,"name":self.name,"color":self.color,"description":self.description,
            "description_html":crate::v4::labels::description_html(&self.description),
            "text_color":super::boards::lists::text_color(&self.color),"archived":self.archived,
            "subscribed":self.subscribed
        })
    }
}

async fn group_labels(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(query): Query<Filter>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = query.paging.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    const FILTER: &str = "FROM project_labels l JOIN namespaces n ON n.id=$1
        WHERE (l.group_id=n.id OR ($2 AND n.traversal_ids @> ARRAY[l.group_id]))
        AND strpos(lower(l.name),lower($3))>0 AND ($4::boolean IS NULL OR l.archived=$4)";
    let search = query.search.as_deref().unwrap_or("");
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FILTER}"))
        .bind(group.id)
        .bind(query.include_ancestor_groups)
        .bind(search)
        .bind(query.archived)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Label> = sqlx::query_as(&format!(
        "SELECT l.id,l.name,l.color,l.description,l.archived,
          EXISTS(SELECT FROM label_subscriptions s WHERE s.label_id=l.id AND s.username=$7 AND s.project_id IS NULL) AS subscribed {FILTER}
         ORDER BY l.name COLLATE \"C\",l.id LIMIT $5 OFFSET $6"
    ))
    .bind(group.id)
    .bind(query.include_ancestor_groups)
    .bind(search)
    .bind(query.archived)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .bind(&actor)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter().map(Label::json).collect::<Vec<_>>(),
        total as u64,
    )
}

pub(super) async fn get_label(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, label)): Path<(String, String)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    let row: Label = sqlx::query_as(
        "SELECT l.id,l.name,l.color,l.description,l.archived,
           EXISTS(SELECT FROM label_subscriptions s WHERE s.label_id=l.id AND s.username=$4 AND s.project_id IS NULL) AS subscribed FROM project_labels l
         JOIN namespaces n ON n.id=$1 AND n.traversal_ids @> ARRAY[l.group_id]
         WHERE l.id=$2 OR l.name=$3 ORDER BY (l.id=$2) DESC NULLS LAST,(l.group_id=$1) DESC,l.id LIMIT 1",
    )
    .bind(group.id)
    .bind(label.parse::<i64>().ok())
    .bind(label)
    .bind(&actor)
    .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row.json()))
}

#[derive(Deserialize)]
pub(super) struct LabelFields {
    pub(super) name: Option<String>,
    pub(super) new_name: Option<String>,
    pub(super) color: Option<String>,
    pub(super) description: Option<String>,
    pub(super) archived: Option<bool>,
}

pub(super) async fn save_label(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    label: Option<&str>,
    fields: LabelFields,
) -> WebResult<Value> {
    let (group, mut tx, actor) = writer_for(app, headers, id, 30, forbidden()).await?;
    let name = fields
        .new_name
        .as_deref()
        .or(fields.name.as_deref())
        .map(labels::name)
        .transpose()?;
    let color = fields.color.as_deref().map(labels::color).transpose()?;
    if let Some(description) = fields.description.as_deref() {
        validate_text(description, 4096, false)?;
    }
    let row: Label = if let Some(label) = label {
        sqlx::query_as("UPDATE project_labels SET name=coalesce($4,name),color=coalesce($5,color),
               description=coalesce($6,description),archived=coalesce($7,archived)
             WHERE group_id=$1 AND id=(SELECT id FROM project_labels WHERE group_id=$1 AND (id=$2 OR name=$3)
                                      ORDER BY (id=$2) DESC NULLS LAST,id LIMIT 1)
             RETURNING id,name,color,description,archived,
             EXISTS(SELECT FROM label_subscriptions s WHERE s.label_id=project_labels.id AND s.username=$8 AND s.project_id IS NULL) AS subscribed")
            .bind(group.id).bind(label.parse::<i64>().ok()).bind(label).bind(name).bind(color)
            .bind(fields.description).bind(fields.archived).bind(&actor)
            .fetch_optional(&mut *tx).await.map_err(labels::db_error)?.ok_or_else(missing)?
    } else {
        sqlx::query_as("INSERT INTO project_labels(group_id,name,color,description,archived)
               VALUES($1,$2,$3,coalesce($4,''),coalesce($5,false)) RETURNING id,name,color,description,archived,false AS subscribed")
            .bind(group.id).bind(name.ok_or_else(||bad_request("Missing label name"))?)
            .bind(color.ok_or_else(||bad_request("Missing label color"))?)
            .bind(fields.description).bind(fields.archived).fetch_one(&mut *tx).await.map_err(labels::db_error)?
    };
    tx.commit().await.map_err(internal)?;
    Ok(row.json())
}

async fn create_label(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(fields): Input<LabelFields>,
) -> WebResult<(StatusCode, Json<Value>)> {
    Ok((
        StatusCode::CREATED,
        Json(save_label(&app, &headers, &id, None, fields).await?),
    ))
}

#[derive(Deserialize)]
struct CollectionEdit {
    label_id: Option<i64>,
    #[serde(flatten)]
    fields: LabelFields,
}

async fn update_collection(
    app: State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(mut input): Input<CollectionEdit>,
) -> WebResult<Json<Value>> {
    let key = labels::collection_key(input.fields.name.take(), input.label_id)?;
    if input.fields.new_name.is_none()
        && input.fields.color.is_none()
        && input.fields.description.is_none()
        && input.fields.archived.is_none()
    {
        return Err(bad_request("No label attributes were supplied"));
    }
    update_label(app, headers, Path((id, key)), Input(input.fields)).await
}

async fn delete_collection(
    app: State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<labels::LabelKey>,
) -> WebResult<StatusCode> {
    let key = labels::collection_key(input.name, input.label_id)?;
    delete_label(app, headers, Path((id, key))).await
}

async fn update_label(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, label)): Path<(String, String)>,
    Input(fields): Input<LabelFields>,
) -> WebResult<Json<Value>> {
    Ok(Json(
        save_label(&app, &headers, &id, Some(&label), fields).await?,
    ))
}

pub(super) async fn delete_label(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, label)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    let (group, mut tx) = writer(&app, &headers, &id, 30).await?;
    let changed = sqlx::query(
        "DELETE FROM project_labels WHERE group_id=$1 AND id=(
        SELECT id FROM project_labels WHERE group_id=$1 AND (id=$2 OR name=$3)
        ORDER BY (id=$2) DESC NULLS LAST,id LIMIT 1)",
    )
    .bind(group.id)
    .bind(label.parse::<i64>().ok())
    .bind(label)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if changed.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn group_milestones(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(query): Query<Filter>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = query.paging.validate()?;
    if query
        .state
        .as_deref()
        .is_some_and(|s| !matches!(s, "active" | "closed"))
    {
        return Err(bad_request("Invalid milestone state"));
    }
    let mut tx = snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    const FILTER: &str = "FROM milestone_details m JOIN namespaces n ON n.id=$1
       JOIN namespaces g ON g.id=m.group_id
       WHERE (g.id=n.id OR ($2 AND n.traversal_ids @> ARRAY[g.id])
              OR ($3 AND g.traversal_ids @> ARRAY[n.id] AND
                   (g.visibility='public' OR (g.visibility='internal' AND forge_can_read_internal($7))
                    OR EXISTS(SELECT FROM namespace_membership a WHERE a.namespace_id=g.id AND a.actor=$7))))
       AND ($4::text IS NULL OR m.state=$4) AND ($5::text IS NULL OR m.title=$5)
       AND (strpos(lower(m.title),lower($6))>0 OR strpos(lower(m.description),lower($6))>0)
       AND ($8::bigint IS NULL OR m.iid=$8)";
    let search = query.search.as_deref().unwrap_or("");
    let total = sqlx::query_scalar::<_, i64>(&format!("SELECT count(*) {FILTER}"))
        .bind(group.id)
        .bind(query.include_ancestors)
        .bind(query.include_descendants)
        .bind(&query.state)
        .bind(&query.title)
        .bind(search)
        .bind(&actor)
        .bind(query.iid)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Value> = sqlx::query_scalar(&format!(
        "SELECT m.data {FILTER}
        ORDER BY m.id DESC LIMIT $9 OFFSET $10"
    ))
    .bind(group.id)
    .bind(query.include_ancestors)
    .bind(query.include_descendants)
    .bind(&query.state)
    .bind(&query.title)
    .bind(search)
    .bind(&actor)
    .bind(query.iid)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.into_iter()
            .map(|m| milestones::body_at(&app, &group.full_path, m))
            .collect::<Vec<_>>(),
        total as u64,
    )
}

async fn get_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, milestone)): Path<(String, i64)>,
) -> WebResult<Json<Value>> {
    let actor = identify_v4(&app.db, &headers).await?;
    let mut tx = snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    let row = milestones::scoped_data(&mut tx, Scope::Group(group.id), milestone).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(milestones::body_at(&app, &group.full_path, row)))
}

async fn create_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(fields): Input<milestones::Fields>,
) -> super::input::WriteResult<(StatusCode, Json<Value>)> {
    let (group, mut tx, _) = writer_for(&app, &headers, &id, 15, milestones::forbidden()).await?;
    let row = milestones::save_in(&mut tx, Scope::Group(group.id), None, fields).await?;
    tx.commit().await.map_err(internal)?;
    Ok((
        StatusCode::CREATED,
        Json(milestones::body_at(&app, &group.full_path, row)),
    ))
}

async fn update_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, milestone)): Path<(String, i64)>,
    Input(fields): Input<milestones::Fields>,
) -> super::input::WriteResult<Json<Value>> {
    let (group, mut tx, _) = writer_for(&app, &headers, &id, 15, milestones::forbidden()).await?;
    let row = milestones::save_in(&mut tx, Scope::Group(group.id), Some(milestone), fields).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(milestones::body_at(&app, &group.full_path, row)))
}

pub(super) async fn delete_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, milestone)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (group, mut tx, _) = writer_for(&app, &headers, &id, 15, milestones::forbidden()).await?;
    let changed = sqlx::query("DELETE FROM project_milestones WHERE group_id=$1 AND id=$2")
        .bind(group.id)
        .bind(milestone)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if changed.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
