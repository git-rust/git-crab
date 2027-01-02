use super::{App, WebResult, bad_request, group_planning::Scope, groups, internal, issues, viewer};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, NaiveDate, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, QueryBuilder};
use std::collections::BTreeMap;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/namespaces/{id}/-/work_items", get(namespace_list))
        .route("/projects/{id}/-/work_items", get(project_list))
        .route("/groups/{id}/-/work_items", get(group_list))
}

type Params = BTreeMap<String, Vec<String>>;

#[derive(Default)]
pub(super) struct Filters {
    pub(super) state: Option<bool>,
    pub(super) ids: Vec<i64>,
    pub(super) iids: Vec<i64>,
    pub(super) types: Vec<String>,
    pub(super) search: Option<String>,
    pub(super) search_fields: Vec<String>,
    pub(super) author: Option<String>,
    pub(super) assignees: Vec<String>,
    pub(super) assignee_wildcard: Option<String>,
    pub(super) labels: Vec<String>,
    pub(super) milestones: Vec<String>,
    pub(super) milestone_wildcard: Option<String>,
    pub(super) confidential: Option<bool>,
    pub(super) reaction: Option<String>,
    pub(super) created_after: Option<DateTime<Utc>>,
    pub(super) created_before: Option<DateTime<Utc>>,
    pub(super) updated_after: Option<DateTime<Utc>>,
    pub(super) updated_before: Option<DateTime<Utc>>,
    pub(super) closed_after: Option<DateTime<Utc>>,
    pub(super) closed_before: Option<DateTime<Utc>>,
    pub(super) due_after: Option<NaiveDate>,
    pub(super) due_before: Option<NaiveDate>,
    pub(super) exclude_labels: Vec<String>,
    pub(super) exclude_assignees: Vec<String>,
    pub(super) exclude_authors: Vec<String>,
    pub(super) exclude_milestones: Vec<String>,
    pub(super) union_labels: Vec<String>,
    pub(super) union_assignees: Vec<String>,
    pub(super) union_authors: Vec<String>,
}

pub(super) const TYPES: [(&str, i64, &str); 4] = [
    ("issue", 1, "Issue"),
    ("incident", 2, "Incident"),
    ("task", 5, "Task"),
    ("ticket", 9, "Ticket"),
];

impl Filters {
    fn from_params(params: &Params) -> WebResult<Self> {
        let value = |key| first(params, key).map(str::to_owned);
        let state = match first(params, "state").unwrap_or("all") {
            "all" => None,
            "opened" => Some(false),
            "closed" => Some(true),
            _ => return Err(bad_request("Invalid work item state")),
        };
        let ids = integers(params, "work_item_type_ids")?;
        let names = split(params, "work_item_type_names");
        let types = if ids.is_empty() && names.is_empty() {
            Vec::new()
        } else {
            // A valid filter for an unimplemented item type returns no work items.
            TYPES
                .iter()
                .filter(|(kind, id, _)| {
                    ids.contains(id) || names.iter().any(|name| name.eq_ignore_ascii_case(kind))
                })
                .map(|(kind, _, _)| (*kind).to_owned())
                .chain(std::iter::once(String::new()))
                .collect()
        };
        let search_fields = split(params, "in");
        if search_fields
            .iter()
            .any(|field| !matches!(field.as_str(), "title" | "description"))
        {
            return Err(bad_request("Invalid work item search field"));
        }
        Ok(Self {
            state,
            ids: integers(params, "ids")?,
            iids: integers(params, "iids")?,
            types,
            search: value("search"),
            search_fields,
            author: value("author_username"),
            assignees: split(params, "assignee_usernames"),
            assignee_wildcard: value("assignee_wildcard_id"),
            labels: split(params, "label_name"),
            milestones: split(params, "milestone_title"),
            milestone_wildcard: value("milestone_wildcard_id"),
            confidential: parsed(params, "confidential")?,
            reaction: value("my_reaction_emoji"),
            created_after: parsed(params, "created_after")?,
            created_before: parsed(params, "created_before")?,
            updated_after: parsed(params, "updated_after")?,
            updated_before: parsed(params, "updated_before")?,
            closed_after: parsed(params, "closed_after")?,
            closed_before: parsed(params, "closed_before")?,
            due_after: date(params, "due_after")?,
            due_before: date(params, "due_before")?,
            exclude_labels: split(params, "not[label_name]"),
            exclude_assignees: split(params, "not[assignee_usernames]"),
            exclude_authors: split(params, "not[author_username]"),
            exclude_milestones: split(params, "not[milestone_title]"),
            union_labels: split(params, "or[label_names]"),
            union_assignees: split(params, "or[assignee_usernames]"),
            union_authors: split(params, "or[author_usernames]"),
        })
    }

    pub(super) fn matching<'a>(
        &'a self,
        select: impl Into<String>,
        actor: &'a str,
        scope: impl Into<Option<Scope>>,
        descendants: bool,
        archived: bool,
    ) -> WebResult<QueryBuilder<'a, Postgres>> {
        let mut query = QueryBuilder::new(select);
        query.push(" FROM forge_projects p CROSS JOIN LATERAL forge_readable_issues(");
        query.push_bind(actor).push(",p.id) i WHERE ");
        match scope.into() {
            None => {
                // Global work item searches use the same per-project access checks as
                // the direct browser route, including the issue tracker visibility.
                query
                    .push("forge_issues_available(p.id,")
                    .push_bind(actor)
                    .push(")");
            }
            Some(Scope::Project(id)) => {
                query.push("p.id=").push_bind(id);
            }
            Some(Scope::Group(id)) if descendants => {
                query
                    .push("forge_project_in_group(p.id,")
                    .push_bind(id)
                    .push(")");
            }
            Some(Scope::Group(_)) => {
                query.push("false");
            }
        }
        if !archived {
            query.push(" AND NOT p.archived");
        }
        if let Some(state) = self.state {
            query.push(" AND i.is_closed=").push_bind(state);
        }
        if let Some(confidential) = self.confidential {
            query.push(" AND i.confidential=").push_bind(confidential);
        }
        if let Some(author) = &self.author {
            query
                .push(" AND lower(i.author)=lower(")
                .push_bind(author)
                .push(")");
        }
        if let Some(search) = self.search.as_deref().filter(|search| !search.is_empty()) {
            query.push(" AND (");
            let mut fields = query.separated(" OR ");
            for field in ["title", "description"] {
                if self.search_fields.is_empty()
                    || self.search_fields.iter().any(|value| value == field)
                {
                    fields
                        .push(format!("strpos(lower(i.{field}),lower("))
                        .push_bind_unseparated(search)
                        .push_unseparated("))>0");
                }
            }
            query.push(")");
        }
        if !self.ids.is_empty() {
            query.push(" AND i.id=ANY(").push_bind(&self.ids).push(")");
        }
        if !self.iids.is_empty() {
            query
                .push(" AND i.iid=ANY(")
                .push_bind(&self.iids)
                .push(")");
        }
        for (values, field) in [
            (&self.types, "i.issue_type"),
            (&self.assignees, "i.assignee_name"),
            (&self.milestones, "i.milestone_title"),
        ] {
            if !values.is_empty() {
                query
                    .push(format!(" AND {field}=ANY("))
                    .push_bind(values)
                    .push(")");
            }
        }
        if !self.labels.is_empty() {
            query.push(" AND i.labels @> ").push_bind(&self.labels);
        }
        match self.assignee_wildcard.as_deref() {
            Some("None") => {
                query.push(" AND i.assignee_id IS NULL");
            }
            Some("Any") => {
                query.push(" AND i.assignee_id IS NOT NULL");
            }
            Some("Me") => {
                query.push(" AND i.assignee_name=$1");
            }
            None => {}
            _ => return Err(bad_request("Invalid assignee wildcard")),
        }
        match self.milestone_wildcard.as_deref() {
            Some("None") => {
                query.push(" AND i.milestone_id IS NULL");
            }
            Some("Any") => {
                query.push(" AND i.milestone_id IS NOT NULL");
            }
            Some("Upcoming") => {
                query.push(
                    " AND i.milestone_id=(SELECT id FROM project_milestones
                  WHERE forge_planning_scope(p.id,project_id,group_id) AND state='active'
                  AND due_date>CURRENT_DATE ORDER BY due_date,id LIMIT 1)",
                );
            }
            Some("Started") => {
                query.push(
                    " AND EXISTS (SELECT FROM project_milestones m WHERE m.id=i.milestone_id
                  AND m.state='active' AND m.start_date<=CURRENT_DATE)",
                );
            }
            None => {}
            _ => return Err(bad_request("Invalid milestone wildcard")),
        }
        if let Some(name) = self.reaction.as_deref() {
            query.push(if name.eq_ignore_ascii_case("none") {
                " AND NOT EXISTS"
            } else {
                " AND EXISTS"
            });
            query.push(" (SELECT FROM issue_awards w WHERE w.issue_id=i.id AND w.username=$1");
            if !name.eq_ignore_ascii_case("any") && !name.eq_ignore_ascii_case("none") {
                query.push(" AND w.name=").push_bind(name);
            }
            query.push(")");
        }
        for (value, predicate) in [
            (&self.created_after, "i.created_at>="),
            (&self.created_before, "i.created_at<="),
            (&self.updated_after, "i.updated_at>="),
            (&self.updated_before, "i.updated_at<="),
            (&self.closed_after, "i.closed_at>="),
            (&self.closed_before, "i.closed_at<="),
        ] {
            if let Some(value) = value {
                query.push(format!(" AND {predicate}")).push_bind(value);
            }
        }
        for (value, predicate) in [
            (&self.due_after, "i.due_date>="),
            (&self.due_before, "i.due_date<="),
        ] {
            if let Some(value) = value {
                query.push(format!(" AND {predicate}")).push_bind(value);
            }
        }
        for (values, field) in [
            (&self.exclude_assignees, "i.assignee_name"),
            (&self.exclude_authors, "i.author"),
            (&self.exclude_milestones, "i.milestone_title"),
        ] {
            if !values.is_empty() {
                query
                    .push(format!(" AND NOT coalesce({field}=ANY("))
                    .push_bind(values)
                    .push("),false)");
            }
        }
        if !self.exclude_labels.is_empty() {
            query
                .push(" AND NOT (i.labels && ")
                .push_bind(&self.exclude_labels)
                .push(")");
        }
        if !self.union_labels.is_empty()
            || !self.union_assignees.is_empty()
            || !self.union_authors.is_empty()
        {
            query
                .push(" AND (i.labels && ")
                .push_bind(&self.union_labels)
                .push(" OR i.assignee_name=ANY(")
                .push_bind(&self.union_assignees)
                .push(") OR i.author=ANY(")
                .push_bind(&self.union_authors)
                .push("))");
        }
        Ok(query)
    }
}

pub(super) async fn count(
    app: &App,
    actor: &str,
    scope: Scope,
    filters: &Filters,
    descendants: bool,
    limit: Option<i32>,
) -> WebResult<i32> {
    let mut query = filters.matching(
        "SELECT count(*)::int FROM (SELECT 1",
        actor,
        scope,
        descendants,
        true,
    )?;
    query.push(" LIMIT ").push_bind(limit).push(") counted");
    query
        .build_query_scalar()
        .fetch_one(&app.db)
        .await
        .map_err(internal)
}

#[derive(Clone, Copy)]
struct Order {
    name: &'static str,
    expression: &'static str,
    cast: &'static str,
    desc: bool,
}

impl Order {
    fn parse(order: Option<&str>, sort: Option<&str>) -> WebResult<Self> {
        let (name, expression, cast) = match order.unwrap_or("created_at") {
            "created_at" => ("created_at", "i.created_at", "timestamptz"),
            "updated_at" => ("updated_at", "i.updated_at", "timestamptz"),
            "closed_at" => ("closed_at", "i.closed_at", "timestamptz"),
            "start_date" => ("start_date", "i.start_date", "date"),
            "due_date" => ("due_date", "i.due_date", "date"),
            "milestone_due" => ("milestone_due", "(i.milestone->>'due_date')::date", "date"),
            "title" => ("title", "lower(i.title)", "text"),
            "popularity" => ("popularity", "i.upvotes", "bigint"),
            "relative_position" => ("relative_position", "i.id", "bigint"),
            _ => return Err(bad_request("Unsupported work item order")),
        };
        let desc = issues::direction(sort)? == "DESC";
        Ok(Self {
            name,
            expression,
            cast,
            desc,
        })
    }

    fn validate_key(self, key: Option<&str>) -> bool {
        match (self.cast, key) {
            (_, None) => true,
            ("timestamptz", Some(key)) => DateTime::parse_from_rfc3339(key).is_ok(),
            ("date", Some(key)) => key.parse::<NaiveDate>().is_ok(),
            ("bigint", Some(key)) => key.parse::<i64>().is_ok(),
            ("text", Some(key)) => key.len() <= 255 && !key.contains('\0'),
            _ => false,
        }
    }
}

#[derive(Deserialize, Serialize)]
struct Cursor {
    id: i64,
    key: Option<String>,
    field: String,
    desc: bool,
    previous: bool,
}

impl Cursor {
    fn decode(value: &str, order: Order) -> WebResult<Self> {
        let invalid = || bad_request("Invalid work item cursor");
        if value.len() > 1024 {
            return Err(invalid());
        }
        let decoded = URL_SAFE_NO_PAD.decode(value).map_err(|_| invalid())?;
        let cursor: Self = serde_json::from_slice(&decoded).map_err(|_| invalid())?;
        if cursor.id < 1
            || cursor.field != order.name
            || cursor.desc != order.desc
            || !order.validate_key(cursor.key.as_deref())
        {
            return Err(invalid());
        }
        Ok(cursor)
    }

    fn header(row: &Row, order: Order, previous: bool) -> WebResult<HeaderValue> {
        let cursor = Self {
            id: row.id,
            key: row.sort_key.clone(),
            field: order.name.to_owned(),
            desc: order.desc,
            previous,
        };
        let encoded = URL_SAFE_NO_PAD.encode(serde_json::to_vec(&cursor).map_err(internal)?);
        HeaderValue::from_str(&encoded).map_err(internal)
    }
}

async fn namespace_list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let scope = match issues::Context::issue_reader_for(&app, actor.clone(), &id).await {
        Ok(context) => Scope::Project(context.project.id),
        Err(error) if error.0 == StatusCode::NOT_FOUND => {
            Scope::Group(groups::planning(&mut tx, &actor, &id).await?.id)
        }
        Err(error) => return Err(error),
    };
    list(&app, &actor, scope, &mut tx, uri).await
}

async fn project_list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let context =
        issues::Context::issue_reader_for(&app, viewer(&app, &headers).await?, &id).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    list(
        &app,
        &context.actor,
        Scope::Project(context.project.id),
        &mut tx,
        uri,
    )
    .await
}

async fn group_list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let group = groups::planning(&mut tx, &actor, &id).await?;
    list(&app, &actor, Scope::Group(group.id), &mut tx, uri).await
}

async fn list(
    app: &App,
    actor: &str,
    scope: Scope,
    db: &mut PgConnection,
    uri: axum::http::Uri,
) -> WebResult<Response> {
    let mut params = Params::new();
    for (name, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        let name = name.strip_suffix("[]").unwrap_or(&name);
        params
            .entry(name.to_owned())
            .or_default()
            .push(value.into_owned());
    }
    let filters = Filters::from_params(&params)?;
    let order = Order::parse(first(&params, "order_by"), first(&params, "sort"))?;
    let limit = parsed::<u32>(&params, "per_page")?.unwrap_or(20);
    if !(1..=100).contains(&limit) {
        return Err(bad_request("Invalid work item page size"));
    }
    let cursor = first(&params, "cursor")
        .filter(|value| !value.is_empty())
        .map(|value| Cursor::decode(value, order))
        .transpose()?;
    let previous = cursor.as_ref().is_some_and(|cursor| cursor.previous);
    let direction = if order.desc ^ previous { "DESC" } else { "ASC" };
    let compare = if order.desc ^ previous { "<" } else { ">" };
    let nulls = if previous { "FIRST" } else { "LAST" };
    let archived = parsed(&params, "include_archived")?.unwrap_or(false);
    let descendants = parsed(&params, "include_descendants")?.unwrap_or(false);
    let mut query = filters.matching(
        format!(
            "WITH matching AS (
            SELECT i.*,p.api_id AS project_number,coalesce(p.display_name,p.name) AS project_name,
                p.owner||'/'||p.name AS project_path, {} AS sort_value",
            order.expression,
        ),
        actor,
        scope,
        descendants,
        archived,
    )?;
    query.push("), selected AS (SELECT * FROM matching");
    if let Some(cursor) = &cursor {
        query.push(" WHERE (");
        if let Some(key) = &cursor.key {
            query
                .push(format!("sort_value {compare} "))
                .push_bind(key)
                .push(format!(
                    "::{} OR (sort_value IS NOT DISTINCT FROM ",
                    order.cast
                ))
                .push_bind(key)
                .push(format!("::{} AND id {compare} ", order.cast))
                .push_bind(cursor.id)
                .push(")");
            if !previous {
                query.push(" OR sort_value IS NULL");
            }
        } else {
            query
                .push(format!("(sort_value IS NULL AND id {compare} "))
                .push_bind(cursor.id)
                .push(")");
            if previous {
                query.push(" OR sort_value IS NOT NULL");
            }
        }
        query.push(")");
    }
    query
        .push(format!(
            " ORDER BY sort_value {direction} NULLS {nulls},id {direction} LIMIT "
        ))
        .push_bind(i64::from(limit) + 1)
        .push(format!(
            ") SELECT {FIELDS} FROM selected i
            JOIN accounts author ON author.username=i.author
            LEFT JOIN accounts assignee ON assignee.username=i.assignee_name
            ORDER BY i.sort_value {direction} NULLS {nulls},i.id {direction}"
        ));
    let mut rows: Vec<Row> = query
        .build_query_as()
        .fetch_all(db)
        .await
        .map_err(internal)?;
    let extra = rows.len() > limit as usize;
    rows.truncate(limit as usize);
    if previous {
        rows.reverse();
    }
    let mut response_headers = HeaderMap::new();
    response_headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    if let Some(last) = rows
        .last()
        .filter(|_| if previous { cursor.is_some() } else { extra })
    {
        let next = Cursor::header(last, order, false)?;
        let mut link = app.origin.clone();
        link.set_path(uri.path());
        let parameters = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
            .filter(|(key, _)| {
                !matches!(
                    key.trim_end_matches("[]"),
                    "cursor" | "private_token" | "access_token" | "job_token"
                )
            });
        link.query_pairs_mut()
            .extend_pairs(parameters)
            .append_pair("cursor", next.to_str().map_err(internal)?);
        response_headers.insert(
            header::LINK,
            format!("<{link}>; rel=\"next\"")
                .parse()
                .map_err(internal)?,
        );
        response_headers.insert("x-next-cursor", next);
    }
    if let Some(first) = rows
        .first()
        .filter(|_| if previous { extra } else { cursor.is_some() })
    {
        response_headers.insert("x-prev-cursor", Cursor::header(first, order, true)?);
    }
    let fields = split(&params, "fields");
    let features = split(&params, "features");
    let items = rows
        .into_iter()
        .map(|row| row.json(app, &fields, &features))
        .collect::<Vec<_>>();
    Ok((response_headers, Json(items)).into_response())
}

const FIELDS: &str = "i.id,i.iid,i.title,i.description,i.is_closed,i.confidential,i.created_at,i.updated_at,i.closed_at,
    i.start_date,i.due_date,i.issue_type,i.upvotes,i.downvotes,i.project_path,i.project_number,i.project_name,
    (SELECT count(DISTINCT n.discussion_id) FROM issue_discussion_notes n WHERE n.issue_id=i.id
       AND (NOT n.internal OR forge_can_read_internal_issue_notes($1,i.project_id))) AS note_count,
    i.author_id,i.author,coalesce(author.display_name,author.username) AS author_name,
    i.assignee_id,i.assignee_name,coalesce(assignee.display_name,assignee.username) AS assignee_display_name,
    i.milestone,to_jsonb(i.sort_value)#>>'{}' AS sort_key,
    coalesce((SELECT jsonb_agg(jsonb_build_object('id',l.id,'title',l.name,'color',l.color,'description',l.description,
        'archived',l.archived,'group_id',l.group_id)
      ORDER BY l.name,l.id) FROM issue_labels x JOIN project_labels l ON l.id=x.label_id
      WHERE x.project_id=i.project_id AND x.issue_iid=i.iid AND forge_planning_scope(i.project_id,l.project_id,l.group_id)),'[]') AS labels,
    CASE WHEN forge_merge_requests_available(i.project_id,$1) THEN
      (SELECT count(*) FROM merge_closing_links link JOIN reviews r ON r.id=link.review_id
        WHERE link.issue_id=i.id AND forge_merge_requests_available(r.project_id,$1)) END AS closing_count";

#[derive(sqlx::FromRow)]
pub(super) struct Row {
    pub(super) id: i64,
    pub(super) iid: i64,
    pub(super) title: String,
    pub(super) description: String,
    pub(super) is_closed: bool,
    pub(super) confidential: bool,
    pub(super) created_at: DateTime<Utc>,
    pub(super) updated_at: DateTime<Utc>,
    pub(super) closed_at: Option<DateTime<Utc>>,
    pub(super) start_date: Option<NaiveDate>,
    pub(super) due_date: Option<NaiveDate>,
    pub(super) note_count: i64,
    pub(super) issue_type: String,
    pub(super) upvotes: i64,
    pub(super) downvotes: i64,
    pub(super) project_path: String,
    project_number: i64,
    project_name: String,
    pub(super) author_id: i64,
    pub(super) author: String,
    pub(super) author_name: String,
    pub(super) assignee_id: Option<i64>,
    pub(super) assignee_name: Option<String>,
    pub(super) assignee_display_name: Option<String>,
    pub(super) milestone: Option<Value>,
    pub(super) labels: Value,
    pub(super) closing_count: Option<i64>,
    sort_key: Option<String>,
}

#[derive(sqlx::FromRow)]
pub(super) struct Detail {
    #[sqlx(flatten)]
    pub(super) row: Row,
    pub(super) archived: bool,
    pub(super) imported: bool,
    pub(super) writable: bool,
    pub(super) discussion_locked: Option<bool>,
    pub(super) description_is_null: bool,
    pub(super) subscribed: bool,
}

pub(super) async fn detail(
    app: &App,
    actor: &str,
    project: uuid::Uuid,
    iid: i64,
) -> WebResult<Option<Detail>> {
    Ok(details(app, actor, project, &[iid]).await?.pop())
}

pub(super) async fn details(
    app: &App,
    actor: &str,
    project: uuid::Uuid,
    iids: &[i64],
) -> WebResult<Vec<Detail>> {
    sqlx::query_as(&format!(
        "WITH selected AS (
            SELECT visible.*,p.api_id AS project_number,coalesce(p.display_name,p.name) AS project_name,
               p.owner||'/'||p.name AS project_path,NULL::bigint AS sort_value,
               (p.archived OR forge_group_archived(p.namespace_id)) AS archived,
               p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) AS writable,
               visible.imported_from <> 'none' AS imported
            FROM forge_readable_issues($1,$2) visible JOIN forge_projects p ON p.id=visible.project_id
            WHERE visible.iid=ANY($3)
         )
         SELECT {FIELDS},i.archived,i.imported,(i.writable AND NOT i.archived) AS writable,
            i.discussion_locked,i.description_is_null,
            forge_thread_subscribed($1,$2,i.iid,NULL) AS subscribed
         FROM selected i JOIN accounts author ON author.username=i.author
         LEFT JOIN accounts assignee ON assignee.username=i.assignee_name
         ORDER BY array_position($3,i.iid)",
    )).bind(actor).bind(project).bind(iids).fetch_all(&app.db).await.map_err(internal)
}

impl Row {
    fn json(mut self, app: &App, fields: &[String], features: &[String]) -> Value {
        let path = format!("/{}/-/work_items/{}", self.project_path, self.iid);
        let author = user(app, self.author_id, &self.author, &self.author_name);
        let mut body = json!({
            "id":self.id,"iid":self.iid,"global_id":format!("gid://gitlab/WorkItem/{}",self.id),
            "title":self.title,"title_html":crate::web::escape(&self.title),
            "state":if self.is_closed {"closed"} else {"opened"},
            "created_at":self.created_at,"updated_at":self.updated_at,"closed_at":self.closed_at,
            "reference":format!("{}#{}",self.project_path,self.iid),"web_path":path,
            "web_url":format!("{}{}",app.origin.origin().ascii_serialization(),path),
            "author":author,"external_author":null,"work_item_type":TYPES.iter().find(|(kind,_,_)| *kind==self.issue_type)
                .map(|(kind,id,name)| json!({"id":id,"name":name,"icon_name":format!("work-item-{kind}")})),
            "confidential":self.confidential,"hidden":false,"user_discussions_count":self.note_count,
            "namespace":{"id":self.project_number,"kind":"project","full_path":self.project_path,"name":self.project_name},
        });
        if let Some(values) = body.as_object_mut() {
            values.retain(|name, _| {
                matches!(name.as_str(), "id" | "iid" | "global_id" | "title")
                    || fields.contains(name)
            });
        }
        if !features.is_empty() {
            if let Some(labels) = self.labels.as_array_mut() {
                for label in labels {
                    let color = label["color"].as_str().unwrap_or_default();
                    label["text_color"] = json!(super::boards::lists::text_color(color));
                    if let Some(fields) = label.as_object_mut() {
                        fields.remove("group_id");
                    }
                }
            }
            let assignees = self
                .assignee_id
                .zip(self.assignee_name.as_deref())
                .map(|(id, username)| {
                    user(
                        app,
                        id,
                        username,
                        self.assignee_display_name.as_deref().unwrap_or(username),
                    )
                })
                .into_iter()
                .collect::<Vec<_>>();
            let milestone = self
                .milestone
                .map(|milestone| super::milestones::body_at(app, &self.project_path, milestone));
            let mut values = json!({
                "labels":{"labels":self.labels,"allows_scoped_labels":false},
                "assignees":assignees,"milestone":milestone,
                "start_and_due_date":{"start_date":self.start_date,"due_date":self.due_date},
                "award_emoji":{"upvotes":self.upvotes,"downvotes":self.downvotes},
                "description":{"description":self.description},
            });
            if let Some(count) = self.closing_count {
                values["development"] = json!({"closing_merge_requests_count":count});
            }
            if let Some(values) = values.as_object_mut() {
                values.retain(|name, _| features.contains(name));
            }
            body["features"] = values;
        }
        body
    }
}

fn user(app: &App, id: i64, username: &str, name: &str) -> Value {
    let mut user = super::profiles::basic(app, id, username);
    user["name"] = json!(name);
    user["web_path"] = json!(format!("/?profile={id}"));
    user
}

fn first<'a>(params: &'a Params, name: &str) -> Option<&'a str> {
    params.get(name)?.first().map(String::as_str)
}

fn split(params: &Params, name: &str) -> Vec<String> {
    params
        .get(name)
        .into_iter()
        .flatten()
        .flat_map(|values| values.split(','))
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_owned)
        .collect()
}

fn integers(params: &Params, name: &str) -> WebResult<Vec<i64>> {
    split(params, name)
        .into_iter()
        .map(|value| {
            value
                .parse()
                .map_err(|_| bad_request("Invalid work item ID"))
        })
        .collect()
}

fn parsed<T: std::str::FromStr>(params: &Params, name: &str) -> WebResult<Option<T>> {
    first(params, name)
        .map(|value| {
            value
                .parse()
                .map_err(|_| bad_request("Invalid work item parameter"))
        })
        .transpose()
}

fn date(params: &Params, name: &str) -> WebResult<Option<NaiveDate>> {
    first(params, name)
        .map(|value| {
            value
                .parse::<NaiveDate>()
                .or_else(|_| value.parse::<DateTime<Utc>>().map(|date| date.date_naive()))
                .map_err(|_| bad_request("Invalid work item date"))
        })
        .transpose()
}
