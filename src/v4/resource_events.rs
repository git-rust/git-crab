use super::{
    Pagination,
    issues::{self, Context},
    metadata::Kind,
    profiles,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

// The caller holds the parent row lock. Diff database IDs, not user-supplied
// names, so inherited labels and no-op updates produce the right history.
#[derive(Default, sqlx::FromRow)]
pub(crate) struct Assignments {
    id: i64,
    labels: Vec<i64>,
    milestone: Option<i64>,
}

impl Assignments {
    pub(crate) async fn load(
        db: &mut PgConnection,
        kind: Kind,
        project: Uuid,
        iid: i64,
    ) -> WebResult<Self> {
        let id = match kind {
            Kind::Issue => "id",
            Kind::Review => "api_id",
        };
        let prefix = kind.prefix();
        sqlx::query_as(&format!("SELECT p.{id} AS id,p.milestone_id AS milestone,
            ARRAY(SELECT label_id FROM {prefix}_labels WHERE project_id=$1 AND {prefix}_iid=$2 ORDER BY label_id) AS labels
            FROM {prefix}s p WHERE project_id=$1 AND iid=$2"))
            .bind(project).bind(iid).fetch_one(db).await.map_err(internal)
    }

    pub(crate) async fn record(
        self,
        db: &mut PgConnection,
        kind: Kind,
        project: Uuid,
        iid: i64,
        actor: &str,
    ) -> WebResult<()> {
        let after = Self::load(db, kind, project, iid).await?;
        if self.labels == after.labels && self.milestone == after.milestone {
            return Ok(());
        }
        // A milestone event captures the state of the issue or review when it
        // was assigned, independently of the milestone's own active/closed state.
        let state = match kind {
            Kind::Issue => {
                "(SELECT CASE WHEN is_closed THEN 'closed' ELSE 'opened' END FROM issues WHERE id=$1)"
            }
            Kind::Review => {
                "coalesce((SELECT CASE action WHEN 'reopened' THEN 'opened' ELSE action END FROM resource_events WHERE review_id=$1 AND kind='state' ORDER BY id DESC LIMIT 1),'opened')"
            }
        };
        // Replacing an issue milestone records only the new assignment.
        // Clearing it still records the previous milestone as removed.
        let record_removal = matches!(kind, Kind::Review) || after.milestone.is_none();
        let prefix = kind.prefix();
        sqlx::query(&format!(
            "INSERT INTO resource_events({prefix}_id,author,kind,action,label_id,milestone_id,milestone_state)
             SELECT $1::bigint,$2::text,'label',action,label_id,NULL::bigint,NULL::text FROM (
                SELECT 'remove' AS action,un.label_id FROM unnest($3::bigint[]) un(label_id) WHERE label_id<>ALL($4)
                UNION ALL
                SELECT 'add',un.label_id FROM unnest($4::bigint[]) un(label_id) WHERE label_id<>ALL($3)
                ORDER BY action,label_id
             ) labels
             UNION ALL
             SELECT $1,$2,'milestone',changes.action,NULL,m.id,{state}
             FROM (VALUES ('remove',$5::bigint),('add',$6::bigint)) changes(action,id)
             JOIN project_milestones m ON m.id=changes.id
             WHERE $5 IS DISTINCT FROM $6 AND (changes.action='add' OR $7)"
        )).bind(after.id).bind(actor).bind(self.labels).bind(after.labels).bind(self.milestone).bind(after.milestone)
            .bind(record_removal).execute(db).await.map_err(internal)?;
        Ok(())
    }
}

pub(crate) async fn review_state(
    db: &mut PgConnection,
    review: Uuid,
    actor: &str,
    state: &str,
) -> WebResult<()> {
    sqlx::query(
        "INSERT INTO resource_events(review_id,author,kind,action)
        SELECT api_id,$2,'state',$3 FROM reviews WHERE id=$1",
    )
    .bind(review)
    .bind(actor)
    .bind(state)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

#[derive(Clone, Copy)]
struct Feed(Kind, &'static str);

pub(super) fn routes() -> Router<App> {
    let mut router = Router::new();
    for (segment, parent, kind) in [
        ("issues", Kind::Issue, "label"),
        ("issues", Kind::Issue, "milestone"),
        ("merge_requests", Kind::Review, "label"),
        ("merge_requests", Kind::Review, "milestone"),
        ("merge_requests", Kind::Review, "state"),
    ] {
        let root = format!("/projects/{{id}}/{segment}/{{iid}}/resource_{kind}_events");
        let feed = Extension(Feed(parent, kind));
        router = router
            .route(&root, get(read).layer(feed))
            .route(&format!("{root}/{{event}}"), get(read).layer(feed));
    }
    router
}

#[derive(Deserialize)]
struct Route {
    id: String,
    iid: i64,
    event: Option<i64>,
}

#[derive(sqlx::FromRow)]
struct Event {
    id: i64,
    author: String,
    user_id: i64,
    created_at: DateTime<Utc>,
    action: String,
    label: Option<Value>,
    milestone: Option<Value>,
    milestone_state: Option<String>,
}

impl Event {
    fn json(self, app: &App, ctx: &Context, feed: Feed, resource: i64) -> Value {
        let mut data = json!({"id":self.id,"created_at":self.created_at,"user":profiles::basic(app,self.user_id,&self.author),
            "resource_id":resource,"resource_type":feed.0.name()});
        if feed.1 == "state" {
            data["state"] = json!(self.action);
            data["source_commit"] = Value::Null;
            data["source_merge_request_id"] = Value::Null;
        } else {
            data["action"] = json!(self.action);
            if feed.1 == "label" {
                data["label"] = self
                    .label
                    .map(|mut label| {
                        label["text_color"] =
                            json!(super::labels::text_color(label["color"].as_str().unwrap()));
                        label["description_html"] = json!(super::labels::description_html(
                            label["description"].as_str().unwrap_or_default()
                        ));
                        label
                    })
                    .unwrap_or_default();
            } else {
                data["milestone"] = self
                    .milestone
                    .map(|m| super::milestones::body(app, &ctx.project, m))
                    .unwrap_or_default();
                data["state"] = json!(self.milestone_state);
            }
        }
        data
    }
}

async fn read(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(feed): Extension<Feed>,
    Path(path): Path<Route>,
    OriginalUri(uri): OriginalUri,
    Query(query): Query<Pagination>,
) -> WebResult<Response> {
    let page = query.validate()?;
    let actor = super::viewer(&app, &headers).await?;
    let ctx = match feed.0 {
        Kind::Issue => Context::issue_reader_for(&app, actor, &path.id).await?,
        Kind::Review => Context::reader_for(&app, actor, &path.id).await?,
    };
    let mut tx = issues::snapshot(&app.db).await?;
    let resource: i64 = match feed.0 {
        Kind::Issue => ctx.readable_issue_id(&mut tx, path.iid).await?,
        Kind::Review => sqlx::query_scalar(
            "SELECT r.api_id FROM reviews r JOIN forge_readable_projects($1) p ON p.id=r.project_id
         WHERE r.project_id=$2 AND r.iid=$3 AND forge_merge_requests_available(p.id,$1)",
        )
        .bind(&ctx.actor)
        .bind(ctx.project.id)
        .bind(path.iid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?,
    };
    let mut filter = format!("e.{}_id=$1 AND e.kind=$2", feed.0.prefix());
    // Deleting a milestone clears its foreign key. Exclude these events
    // from both the page and its count without erasing stored history.
    if feed.1 == "milestone" {
        filter.push_str(" AND e.milestone_id IS NOT NULL");
    }
    let rows=sqlx::query_as::<_,Event>(&format!(
        "SELECT e.id,e.author,a.api_id AS user_id,e.created_at,e.action,e.milestone_state,
         CASE WHEN l.id IS NOT NULL THEN jsonb_build_object('id',l.id,'name',l.name,'color',l.color,
            'description',l.description,'archived',l.archived) END AS label,m.data AS milestone
         FROM resource_events e JOIN accounts a ON a.username=e.author
         LEFT JOIN project_labels l ON l.id=e.label_id AND forge_planning_scope($3,l.project_id,l.group_id)
         LEFT JOIN milestone_details m ON m.id=e.milestone_id AND forge_planning_scope($3,m.project_id,m.group_id)
         WHERE {filter} AND ($4::bigint IS NULL OR e.id=$4) ORDER BY e.id LIMIT $5 OFFSET $6"
    )).bind(resource).bind(feed.1).bind(ctx.project.id).bind(path.event)
        .bind(i64::from(page.size)).bind(if path.event.is_some(){0}else{page.offset() as i64})
        .fetch_all(&mut *tx).await.map_err(internal)?;
    let mut rows: Vec<_> = rows
        .into_iter()
        .map(|e| e.json(&app, &ctx, feed, resource))
        .collect();
    if path.event.is_some() {
        return Ok(Json(rows.pop().ok_or_else(missing)?).into_response());
    }
    let count: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM resource_events e WHERE {filter}"
    ))
    .bind(resource)
    .bind(feed.1)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, count as u64)
}
