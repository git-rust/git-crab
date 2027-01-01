pub(super) mod subscriptions;

use super::{
    Pagination, bad_request,
    input::Input,
    issues::{Context, forbidden, snapshot, validate_text},
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::collections::BTreeSet;
use uuid::Uuid;

pub(crate) fn name(input: &str) -> WebResult<&str> {
    let value = input.trim();
    validate_text(value, 255, true)?;
    if value.contains(',') || value.chars().any(char::is_control) {
        return Err(bad_request("Invalid label name"));
    }
    Ok(value)
}

pub(crate) fn color(value: &str) -> WebResult<&str> {
    if value.len() == 7
        && value.starts_with('#')
        && value.as_bytes()[1..].iter().all(u8::is_ascii_hexdigit)
    {
        Ok(value)
    } else {
        Err(bad_request(
            "Use a six-digit hexadecimal color, for example #336699",
        ))
    }
}

pub(super) fn description_html(description: &str) -> String {
    let rendered = super::web_repository::markdown::render(description);
    if let Some(inline) = rendered
        .strip_prefix("<p>")
        .and_then(|value| value.strip_suffix("</p>\n"))
        && !inline.contains("</p>")
    {
        return inline.to_owned();
    }
    rendered
}

pub(super) fn text_color(color: &str) -> &'static str {
    let rgb = u32::from_str_radix(&color[1..], 16).expect("database color constraint");
    let contrast = 299 * (rgb >> 16) + 587 * ((rgb >> 8) & 255) + 114 * (rgb & 255);
    if contrast >= 128000 {
        "#333333"
    } else {
        "#FFFFFF"
    }
}

#[derive(sqlx::FromRow)]
struct Label {
    id: i64,
    group_id: Option<i64>,
    name: String,
    color: String,
    description: String,
    description_provided: bool,
    archived: bool,
    priority: Option<i32>,
    opened: i64,
    closed: i64,
    open_reviews: i64,
    subscribed: bool,
}
impl Label {
    fn json(&self, counts: bool) -> Value {
        // Group labels and older writers use the text column alone.
        let description =
            (self.description_provided || self.group_id.is_some() || !self.description.is_empty())
                .then_some(&self.description);
        let mut body = json!({"id":self.id,"name":self.name,"description":description,"color":self.color,
            "text_color":text_color(&self.color),
            "description_html":description_html(&self.description),
            "archived":self.archived,"subscribed":self.subscribed,"priority":self.priority,"is_project_label":self.group_id.is_none()});
        if counts {
            body["open_issues_count"] = self.opened.into();
            body["closed_issues_count"] = self.closed.into();
            body["open_merge_requests_count"] = self.open_reviews.into();
        }
        body
    }
}
const SELECT: &str = "SELECT l.*,counts.opened,counts.closed,mrs.open_reviews,
    EXISTS(SELECT FROM label_subscriptions s WHERE s.label_id=l.id AND s.username=$3
        AND (s.project_id IS NULL OR s.project_id=$2)) AS subscribed FROM project_labels l
    CROSS JOIN LATERAL (SELECT count(*) FILTER (WHERE NOT i.is_closed) AS opened,
    count(*) FILTER (WHERE i.is_closed) AS closed FROM issue_labels x
    JOIN LATERAL forge_readable_issues($3,x.project_id) i ON i.iid=x.issue_iid
    WHERE $1::uuid[] IS NOT NULL AND x.project_id=$2 AND x.label_id=l.id) counts
    CROSS JOIN LATERAL (SELECT count(*) AS open_reviews FROM review_labels x
    JOIN reviews r ON r.project_id=x.project_id AND r.iid=x.review_iid
    WHERE x.project_id=$2 AND x.label_id=l.id AND r.id<>ALL($1::uuid[])) mrs";

// Git refs are authoritative for closed and merged requests on both transports.
async fn inactive_reviews(app: &App, ctx: &Context, counts: bool) -> WebResult<Option<Vec<Uuid>>> {
    if !counts {
        return Ok(None);
    }
    if ctx.permission < Permission::Read || !ctx.project.code_visible() {
        return Ok(Some(Vec::new()));
    }
    let repo = crate::repository::Repo::authorized(
        app,
        ctx.actor.clone(),
        ctx.project.id,
        ctx.permission,
    )?;
    Ok(Some(
        super::merge_requests::states(&app.db, &repo)
            .await?
            .into_keys()
            .collect(),
    ))
}

async fn lookup(
    conn: &mut PgConnection,
    project: Uuid,
    key: &str,
    inactive: Option<&[Uuid]>,
    viewer: Option<&str>,
) -> WebResult<Label> {
    sqlx::query_as(&format!(
        "{SELECT} WHERE (l.project_id=$2 OR ($6 AND forge_project_in_group($2,l.group_id)))
        AND (l.id=$4 OR l.name=$5)
        ORDER BY (l.id=$4) DESC NULLS LAST,(l.project_id=$2) DESC NULLS LAST,l.id LIMIT 1"
    ))
    .bind(inactive)
    .bind(project)
    .bind(viewer.unwrap_or_default())
    .bind(key.parse::<i64>().ok())
    .bind(key)
    .bind(viewer.is_some())
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

pub(super) async fn lock(conn: &mut PgConnection, project: Uuid) -> WebResult<()> {
    sqlx::query("SELECT id FROM forge_projects WHERE id=$1 FOR NO KEY UPDATE")
        .bind(project)
        .fetch_one(conn)
        .await
        .map_err(internal)?;
    Ok(())
}

impl Context {
    pub(super) fn require_writer(&self) -> WebResult<()> {
        if self.permission >= Permission::Write {
            Ok(())
        } else {
            Err(forbidden())
        }
    }
}

#[derive(Deserialize)]
pub(super) struct List {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
    archived: Option<bool>,
    #[serde(default, deserialize_with = "super::boolean")]
    with_counts: bool,
    #[serde(default = "include_ancestors", deserialize_with = "super::boolean")]
    include_ancestor_groups: bool,
}

fn include_ancestors() -> bool {
    true
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<List>,
) -> WebResult<Response> {
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    let ctx = Context::issue_reader_for(&app, actor, &id).await?;
    let page = q.pagination.validate()?;
    let inactive = inactive_reviews(&app, &ctx, q.with_counts).await?;
    let search = q.search.as_deref().unwrap_or("");
    let mut tx = snapshot(&app.db).await?;
    let can_read_mrs = !q.with_counts
        || (ctx.permission >= Permission::Read
            && ctx.project.code_visible()
            && super::merge_request_access::existing_access(&mut tx, ctx.project.id, &ctx.actor)
                .await?);
    let filter = "WHERE (l.project_id=$2 OR ($6 AND forge_project_in_group($2,l.group_id)))
        AND ($4::boolean IS NULL OR l.archived=$4) AND strpos(lower(l.name),lower($5))>0";
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM project_labels WHERE (project_id=$1 OR ($4 AND forge_project_in_group($1,group_id)))
        AND ($2::boolean IS NULL OR archived=$2) AND strpos(lower(name),lower($3))>0",
    )
    .bind(ctx.project.id)
    .bind(q.archived)
    .bind(search)
    .bind(q.include_ancestor_groups)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let mut labels: Vec<Label> = sqlx::query_as(&format!(
        "{SELECT} {filter} ORDER BY l.name COLLATE \"C\",l.id LIMIT $7 OFFSET $8"
    ))
    .bind(inactive.as_deref())
    .bind(ctx.project.id)
    .bind(&ctx.actor)
    .bind(q.archived)
    .bind(search)
    .bind(q.include_ancestor_groups)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    if !can_read_mrs {
        for label in &mut labels {
            label.open_reviews = 0;
        }
    }
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        labels.iter().map(|l| l.json(q.with_counts)).collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
pub(super) struct Counts {
    #[serde(default, deserialize_with = "super::boolean")]
    with_counts: bool,
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
    Query(q): Query<Counts>,
) -> WebResult<Json<Value>> {
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    let ctx = Context::issue_reader_for(&app, actor, &id).await?;
    let inactive = inactive_reviews(&app, &ctx, q.with_counts).await?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let mut label = lookup(
        &mut conn,
        ctx.project.id,
        &key,
        inactive.as_deref(),
        Some(&ctx.actor),
    )
    .await?;
    if q.with_counts
        && (ctx.permission < Permission::Read
            || !ctx.project.code_visible()
            || !super::merge_request_access::existing_access(&mut conn, ctx.project.id, &ctx.actor)
                .await?)
    {
        label.open_reviews = 0;
    }
    Ok(Json(label.json(q.with_counts)))
}

#[derive(Deserialize)]
pub(super) struct New {
    name: String,
    color: String,
    description: Option<String>,
    #[serde(default)]
    archived: bool,
    priority: Option<i32>,
}

pub(super) fn db_error(error: sqlx::Error) -> WebError {
    if error
        .as_database_error()
        .is_some_and(|e| e.is_unique_violation())
    {
        WebError(StatusCode::CONFLICT, "Label already exists")
    } else {
        internal(error)
    }
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<New>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let ctx = Context::load(&app, &headers, &id).await?;
    ctx.require_writer()?;
    let description = input.description.as_deref().unwrap_or_default();
    validate_text(description, 4096, false)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock(&mut tx, ctx.project.id).await?;
    let key: i64 = sqlx::query_scalar(
        "INSERT INTO project_labels(project_id,name,color,description,description_provided,archived,priority)
        VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id",
    )
    .bind(ctx.project.id)
    .bind(name(&input.name)?)
    .bind(color(&input.color)?)
    .bind(description)
    .bind(input.description.is_some())
    .bind(input.archived)
    .bind(input.priority)
    .fetch_one(&mut *tx)
    .await
    .map_err(db_error)?;
    let result = lookup(&mut tx, ctx.project.id, &key.to_string(), None, None).await?;
    tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(result.json(false))))
}

#[derive(Deserialize)]
pub(super) struct Edit {
    name: Option<String>,
    label_id: Option<i64>,
    new_name: Option<String>,
    color: Option<String>,
    #[serde(default, deserialize_with = "super::present")]
    description: Option<Option<String>>,
    archived: Option<bool>,
    #[serde(default, deserialize_with = "super::present")]
    priority: Option<Option<i32>>,
}

async fn change(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    key: &str,
    input: Edit,
) -> WebResult<Json<Value>> {
    let ctx = Context::load(app, headers, id).await?;
    ctx.require_writer()?;
    if input.new_name.is_none()
        && input.color.is_none()
        && input.description.is_none()
        && input.archived.is_none()
        && input.priority.is_none()
    {
        return Err(bad_request("No label attributes were supplied"));
    }
    if let Some(Some(text)) = &input.description {
        validate_text(text, 4096, false)?;
    }
    // Omission preserves both columns. JSON null clears the text and its presence bit.
    let provided = input.description.as_ref().map(Option::is_some);
    let description = input.description.map(Option::unwrap_or_default);
    let mut tx = app.db.begin().await.map_err(internal)?;
    lock(&mut tx, ctx.project.id).await?;
    let current = lookup(&mut tx, ctx.project.id, key, None, None).await?;
    sqlx::query(
        "UPDATE project_labels SET name=coalesce($2,name),color=coalesce($3,color),
        description=coalesce($4,description),description_provided=coalesce($8,description_provided),
        archived=coalesce($5,archived),priority=CASE WHEN $6 THEN $7 ELSE priority END WHERE id=$1",
    )
    .bind(current.id)
    .bind(input.new_name.as_deref().map(name).transpose()?)
    .bind(input.color.as_deref().map(color).transpose()?)
    .bind(description)
    .bind(input.archived)
    .bind(input.priority.is_some())
    .bind(input.priority.flatten())
    .bind(provided)
    .execute(&mut *tx)
    .await
    .map_err(db_error)?;
    let result = lookup(
        &mut tx,
        ctx.project.id,
        &current.id.to_string(),
        None,
        Some(&ctx.actor),
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(result.json(false)))
}

pub(super) async fn writer(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(uuid::Uuid, sqlx::Transaction<'static, sqlx::Postgres>)> {
    let (actor, token) = crate::access::authenticated_v4(&app.db, headers).await?;
    let ctx = Context::issue_member_for(app, actor, id).await?;
    ctx.require_writer()?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    ctx.lock_issue_membership(&mut tx).await?;
    if !super::issues::available(&mut *tx, ctx.project.id, &ctx.actor).await? {
        return Err(forbidden());
    }
    crate::access::lock_token(&mut tx, &ctx.actor, &token).await?;
    lock(&mut tx, ctx.project.id).await?;
    Ok((ctx.project.id, tx))
}

pub(super) async fn save_form(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    id: Option<i64>,
    name: String,
    color: String,
    description: String,
) -> WebResult<()> {
    if let Some(id) = id {
        let edit = Edit {
            new_name: Some(name),
            color: Some(color),
            description: Some(Some(description)),
            name: None,
            label_id: None,
            archived: None,
            priority: None,
        };
        let _ = change(app, headers, path, &id.to_string(), edit).await?;
    } else {
        let new = New {
            name,
            color,
            description: Some(description),
            archived: false,
            priority: None,
        };
        let _ = create(
            State(app.clone()),
            headers.clone(),
            Path(path.to_owned()),
            Input(new),
        )
        .await?;
    }
    Ok(())
}

pub(super) async fn edit(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
    Input(input): Input<Edit>,
) -> WebResult<Json<Value>> {
    // The deprecated collection PUT /labels/promote overlaps this route.
    // Keep GET and DELETE available for labels actually named "promote".
    if key == "promote" {
        let name = input
            .name
            .ok_or_else(|| bad_request("Missing label name"))?;
        return super::group_planning::promote_label(State(app), headers, Path((id, name))).await;
    }
    change(&app, &headers, &id, &key, input).await
}
pub(super) async fn edit_collection(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<Edit>,
) -> WebResult<Json<Value>> {
    let key = collection_key(input.name.clone(), input.label_id)?;
    change(&app, &headers, &id, &key, input).await
}

pub(super) fn collection_key(name: Option<String>, label_id: Option<i64>) -> WebResult<String> {
    match (name, label_id) {
        (Some(name), None) => Ok(name),
        (None, Some(id)) => Ok(id.to_string()),
        _ => Err(bad_request("Supply name or label_id")),
    }
}

#[derive(Deserialize)]
pub(super) struct LabelKey {
    pub(super) name: Option<String>,
    pub(super) label_id: Option<i64>,
}

pub(super) async fn delete_collection(
    app: State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<LabelKey>,
) -> WebResult<StatusCode> {
    let key = collection_key(input.name, input.label_id)?;
    delete(app, headers, Path((id, key))).await
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, key)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    let (project, mut tx) = writer(&app, &headers, &id).await?;
    let record = lookup(&mut tx, project, &key, None, None).await?;
    sqlx::query("DELETE FROM project_labels WHERE id=$1")
        .bind(record.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
#[serde(untagged)]
pub(super) enum Names {
    Text(String),
    List(Vec<String>),
}
impl Names {
    fn parsed(&self) -> WebResult<BTreeSet<String>> {
        let values = match self {
            Self::Text(raw) if raw.trim().is_empty() => vec![],
            Self::Text(raw) => raw.split(',').collect(),
            Self::List(v) => v.iter().map(String::as_str).collect(),
        };
        if values.len() > 100 {
            return Err(bad_request("At most 100 labels are allowed"));
        }
        values
            .into_iter()
            .map(|n| name(n).map(str::to_owned))
            .collect()
    }
}

pub(super) enum ReviewLabels {
    Replace(Vec<i64>),
    Append(Vec<i64>),
    Remove(Vec<i64>),
}

impl ReviewLabels {
    pub(super) async fn apply(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
        iid: i64,
    ) -> WebResult<()> {
        let ids = match self {
            Self::Replace(ids) | Self::Append(ids) | Self::Remove(ids) => ids,
        };
        let selected: Vec<i64> = sqlx::query_scalar(
            "SELECT id FROM project_labels WHERE id=ANY($1) AND NOT archived
             AND forge_planning_scope($2,project_id,group_id) FOR SHARE",
        )
        .bind(ids)
        .bind(project)
        .fetch_all(&mut *conn)
        .await
        .map_err(internal)?;
        if selected.len() != ids.len() {
            return Err(bad_request("Invalid label selection"));
        }
        let previous: BTreeSet<i64> = sqlx::query_scalar(
            "SELECT label_id FROM review_labels WHERE project_id=$1 AND review_iid=$2",
        )
        .bind(project)
        .bind(iid)
        .fetch_all(&mut *conn)
        .await
        .map_err(internal)?
        .into_iter()
        .collect();
        let selected: BTreeSet<_> = selected.into_iter().collect();
        let wanted = match self {
            Self::Replace(_) => selected,
            Self::Append(_) => &previous | &selected,
            Self::Remove(_) => &previous - &selected,
        };
        if wanted.len() > 100 {
            return Err(bad_request("At most 100 labels are allowed"));
        }
        let removed: Vec<_> = previous.difference(&wanted).copied().collect();
        let added: Vec<_> = wanted.difference(&previous).copied().collect();
        if !removed.is_empty() {
            sqlx::query("DELETE FROM review_labels WHERE project_id=$1 AND review_iid=$2 AND label_id=ANY($3)")
                .bind(project).bind(iid).bind(removed).execute(&mut *conn).await.map_err(internal)?;
        }
        if !added.is_empty() {
            sqlx::query("INSERT INTO review_labels(project_id,review_iid,label_id) SELECT $1,$2,unnest($3::bigint[])")
                .bind(project).bind(iid).bind(added).execute(conn).await.map_err(internal)?;
        }
        Ok(())
    }
}

#[derive(Default, Deserialize)]
pub(super) struct Changes {
    labels: Option<Names>,
    add_labels: Option<Names>,
    remove_labels: Option<Names>,
}
impl Changes {
    pub(super) fn for_push(add: Vec<String>, remove: Vec<String>) -> Self {
        Self {
            labels: None,
            add_labels: (!add.is_empty()).then_some(Names::List(add)),
            remove_labels: (!remove.is_empty()).then_some(Names::List(remove)),
        }
    }

    pub(super) fn requested(&self) -> bool {
        self.labels.is_some() || self.add_labels.is_some() || self.remove_labels.is_some()
    }
    pub(super) async fn apply(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
        kind: super::metadata::Kind,
        iid: i64,
    ) -> WebResult<bool> {
        if !self.requested() {
            return Ok(false);
        }
        let kind = kind.prefix();
        let previous:BTreeSet<String>=sqlx::query_scalar(&format!("SELECT l.name FROM {kind}_labels x JOIN project_labels l ON l.id=x.label_id WHERE x.project_id=$1 AND x.{kind}_iid=$2"))
            .bind(project).bind(iid).fetch_all(&mut *conn).await.map_err(internal)?.into_iter().collect();
        let mut wanted = if let Some(set) = &self.labels {
            set.parsed()?
        } else {
            previous.clone()
        };
        if let Some(add) = &self.add_labels {
            wanted.extend(add.parsed()?);
        }
        if let Some(remove) = &self.remove_labels {
            for key in remove.parsed()? {
                wanted.remove(&key);
            }
        }
        if previous == wanted {
            return Ok(false);
        }
        if wanted.len() > 100 {
            return Err(bad_request("At most 100 labels are allowed"));
        }
        let removed: Vec<_> = previous.difference(&wanted).collect();
        let added: Vec<_> = wanted.difference(&previous).collect();
        sqlx::query(&format!("DELETE FROM {kind}_labels x USING project_labels l WHERE x.project_id=$1 AND x.{kind}_iid=$2
            AND x.label_id=l.id AND l.name=ANY($3)")).bind(project).bind(iid).bind(&removed).execute(&mut *conn).await.map_err(internal)?;
        sqlx::query(
            "INSERT INTO project_labels(project_id,name)
                     SELECT $1,wanted FROM unnest($2::text[]) AS names(wanted)
                     WHERE NOT EXISTS (SELECT FROM project_labels l WHERE l.name=wanted
                       AND forge_planning_scope($1,l.project_id,l.group_id))
                     ON CONFLICT(project_id,name) DO NOTHING",
        )
        .bind(project)
        .bind(&added)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
        sqlx::query(&format!("INSERT INTO {kind}_labels(project_id,{kind}_iid,label_id)
            SELECT $1,$2,id FROM (
                SELECT DISTINCT ON (l.name) l.id FROM project_labels l
                LEFT JOIN namespaces n ON n.id=l.group_id
                WHERE l.name=ANY($3) AND forge_planning_scope($1,l.project_id,l.group_id)
                ORDER BY l.name,(l.project_id=$1) DESC NULLS LAST,cardinality(n.traversal_ids) DESC,l.id
            ) chosen"))
            .bind(project).bind(iid).bind(&added).execute(conn).await.map_err(internal)?;
        Ok(true)
    }
}
