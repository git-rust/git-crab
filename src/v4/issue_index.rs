use super::{
    Pagination, bad_request,
    group_planning::Scope,
    issues, metadata, viewer,
    visible_issue::{FIELDS, VISIBLE, Visible},
};
use crate::{
    App,
    access::{WebError, WebResult, internal},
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
use sqlx::{Postgres, QueryBuilder};

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/issues", get(list))
        .route("/issues_statistics", get(statistics))
        .route("/projects/{id}/issues_statistics", get(project_statistics))
        .route("/groups/{id}/issues", get(group_list))
        .route("/groups/{id}/milestones/{num}/issues", get(group_milestone))
        .route("/groups/{id}/issues_statistics", get(group_statistics))
}

#[derive(Clone, Copy, Deserialize)]
enum MilestoneWildcard {
    Any,
    None,
    Upcoming,
    Started,
}

#[derive(Deserialize)]
struct Filter {
    scope: Option<String>,
    state: Option<String>,
    search: Option<String>,
    author_id: Option<i64>,
    author_username: Option<String>,
    confidential: Option<bool>,
    #[serde(skip)]
    group_milestone: Option<i64>,
    milestone: Option<String>,
    milestone_id: Option<MilestoneWildcard>,
    #[serde(flatten)]
    metadata: metadata::Filter,
    #[serde(flatten)]
    paging: Pagination,
    sort: Option<String>,
    order_by: Option<String>,
}

impl Filter {
    fn query<'a>(
        &'a self,
        projection: &str,
        actor: &'a str,
        filter_state: bool,
        container: Option<Scope>,
    ) -> WebResult<QueryBuilder<'a, Postgres>> {
        let mut q = QueryBuilder::new(format!(
            "SELECT {projection} FROM forge_issues raw {VISIBLE} WHERE p.actor="
        ));
        q.push_bind(actor);
        match container {
            Some(Scope::Group(group)) => {
                q.push(" AND forge_project_in_group(p.id,")
                    .push_bind(group)
                    .push(")");
            }
            Some(Scope::Project(project)) => {
                q.push(" AND p.id=").push_bind(project);
            }
            None => {}
        }
        let scope = self.scope.as_deref().unwrap_or(if container.is_some() {
            "all"
        } else {
            "created_by_me"
        });
        if scope != "all" && actor.is_empty() {
            return Err(WebError(
                StatusCode::UNAUTHORIZED,
                "Authentication required",
            ));
        }
        match scope {
            "created_by_me" | "created-by-me" => {
                q.push(" AND i.author=$1");
            }
            "assigned_to_me" | "assigned-to-me" => {
                q.push(" AND i.assignee_name=$1");
            }
            "all" => {}
            _ => return Err(bad_request("Invalid issue scope")),
        }
        let closed = match self.state.as_deref().unwrap_or("all") {
            "all" => None,
            "opened" => Some(false),
            "closed" => Some(true),
            _ => return Err(bad_request("Invalid issue state")),
        };
        if filter_state && let Some(closed) = closed {
            q.push(" AND i.is_closed=").push_bind(closed);
        }
        if self.author_id.is_some() && self.author_username.is_some() {
            return Err(bad_request("Supply author_id or author_username"));
        }
        if let Some(id) = self.author_id {
            q.push(" AND i.author_id=").push_bind(id);
        }
        if let Some(name) = self.author_username.as_deref() {
            q.push(" AND i.author=").push_bind(name);
        }
        if let Some(private) = self.confidential {
            q.push(" AND i.confidential=").push_bind(private);
        }
        if let Some(term) = self.search.as_deref().filter(|s| !s.is_empty()) {
            q.push(" AND (strpos(lower(i.title),lower(")
                .push_bind(term)
                .push("))>0 OR strpos(lower(i.description),lower(")
                .push_bind(term)
                .push("))>0)");
        }
        if let Some(id) = self.group_milestone {
            q.push(" AND i.milestone_id=").push_bind(id);
        }
        let milestone = match (self.milestone_id, self.milestone.as_deref()) {
            (Some(_), Some(_)) => return Err(bad_request("Supply milestone or milestone_id")),
            (None, Some(name)) if name.eq_ignore_ascii_case("any") => Some(MilestoneWildcard::Any),
            (None, Some(name)) if name.eq_ignore_ascii_case("none") => {
                Some(MilestoneWildcard::None)
            }
            (None, Some(name)) if name.trim().is_empty() => None,
            (None, Some(name)) => {
                q.push(" AND i.milestone_title=").push_bind(name);
                None
            }
            (wildcard, None) => wildcard,
        };
        match milestone {
            Some(MilestoneWildcard::Any) => {
                q.push(" AND i.milestone_id IS NOT NULL");
            }
            Some(MilestoneWildcard::None) => {
                q.push(" AND i.milestone_id IS NULL");
            }
            Some(MilestoneWildcard::Upcoming) => {
                // The REST API picks the next active milestone by due date per project.
                q.push(
                    " AND i.milestone_id=(SELECT id FROM project_milestones
                    WHERE forge_planning_scope(p.id,project_id,group_id) AND state='active' AND due_date>CURRENT_DATE
                    ORDER BY due_date,id LIMIT 1)",
                );
            }
            Some(MilestoneWildcard::Started) => {
                q.push(
                    " AND EXISTS (SELECT 1 FROM project_milestones m WHERE m.id=i.milestone_id
                    AND m.state='active' AND m.start_date<=CURRENT_DATE)",
                );
            }
            None => {}
        }
        let (assigned, id) = self.metadata.assignee()?;
        if let Some(assigned) = assigned {
            q.push(" AND (i.assignee_id IS NOT NULL)=")
                .push_bind(assigned);
        }
        if let Some(id) = id {
            q.push(" AND i.assignee_id=").push_bind(id);
        }
        if let Some(name) = self.metadata.assignee_username.as_deref() {
            q.push(" AND i.assignee_name=").push_bind(name);
        }
        let (labeled, labels) = self.metadata.labels();
        if let Some(labeled) = labeled {
            q.push(" AND (cardinality(i.labels)>0)=").push_bind(labeled);
        }
        if !labels.is_empty() {
            q.push(" AND i.labels @> ")
                .push_bind(labels)
                .push("::text[]");
        }
        Ok(q)
    }
}
async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    list_in(&app, &uri, q, &actor, None).await
}

async fn group_list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    list_in(&app, &uri, q, &actor, Some(&id)).await
}

async fn group_milestone(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, num)): Path<(String, i64)>,
    Query(mut q): Query<Filter>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    q.group_milestone = Some(num);
    list_in(&app, &uri, q, &actor, Some(&id)).await
}

async fn list_in(
    app: &App,
    uri: &axum::http::Uri,
    q: Filter,
    actor: &str,
    group: Option<&str>,
) -> WebResult<Response> {
    let page = q.paging.validate()?;
    let order = match q.order_by.as_deref().unwrap_or("created_at") {
        "created_at" => "i.created_at",
        "updated_at" => "i.updated_at",
        "due_date" => "i.due_date",
        "title" => "lower(i.title)",
        _ => return Err(bad_request("Unsupported issue order")),
    };
    let direction = issues::direction(q.sort.as_deref())?;
    let mut tx = issues::snapshot(&app.db).await?;
    let namespace = match group {
        Some(group) => Some(super::groups::planning(&mut tx, actor, group).await?),
        None => None,
    };
    let group = namespace.as_ref().map(|ns| Scope::Group(ns.id));
    if let Some((scope, num)) = group.zip(q.group_milestone) {
        super::milestones::scoped_data(&mut tx, scope, num).await?;
    }
    let total: i64 = q
        .query("count(*)", actor, true, group)?
        .build_query_scalar()
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let mut sql = q.query(FIELDS, actor, true, group)?;
    sql.push(format!(
        " ORDER BY {order} {direction} NULLS LAST, i.id {direction} LIMIT "
    ))
    .push_bind(i64::from(page.size))
    .push(" OFFSET ")
    .push_bind(page.offset() as i64);
    let rows: Vec<Visible> = sql
        .build_query_as()
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let group_scope = namespace.filter(|_| q.group_milestone.is_none());
    let items = rows
        .into_iter()
        .map(|row| match &group_scope {
            Some(ns) => row.group_json(app, &ns.full_path),
            None => row.json(app),
        })
        .collect();
    page.response(&app.origin, uri, items, total as u64)
}
async fn statistics(
    State(app): State<App>,
    headers: HeaderMap,
    Query(q): Query<Filter>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    stats_in(issues::snapshot(&app.db).await?, &actor, q, None).await
}

async fn group_statistics(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Filter>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let group = super::groups::planning(&mut tx, &actor, &id).await?;
    stats_in(tx, &actor, q, Some(Scope::Group(group.id))).await
}

async fn project_statistics(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Filter>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    let mut tx = issues::snapshot(&app.db).await?;
    let project = super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS)
        .await
        .map_err(super::project_error)?;
    stats_in(tx, &actor, q, Some(Scope::Project(project.id))).await
}

async fn stats_in(
    mut tx: sqlx::Transaction<'_, Postgres>,
    actor: &str,
    q: Filter,
    container: Option<Scope>,
) -> WebResult<Json<Value>> {
    let (all, closed): (i64, i64) = q
        .query(
            "count(*), count(*) FILTER (WHERE i.is_closed)",
            actor,
            false,
            container,
        )?
        .build_query_as()
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(
        json!({"statistics":{"counts":{"all":all,"closed":closed,"opened":all-closed}}}),
    ))
}
