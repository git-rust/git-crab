use super::super::input::Input;
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
    v4::wiki::web::article_suffix,
};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

// The path before the slug in the suffix that forge_recent_item returns for a wiki page.
const WIKI: &str = "/-/wikis/";

#[derive(Deserialize, Serialize, sqlx::Type)]
#[sqlx(type_name = "text", rename_all = "lowercase")]
#[serde(rename_all = "lowercase")]
pub(in crate::v4) enum Kind {
    Issue,
    Review,
    Wiki,
}
impl Kind {
    fn name(&self) -> &'static str {
        match self {
            Self::Issue => "issue",
            Self::Review => "review",
            Self::Wiki => "wiki",
        }
    }
}
#[derive(Deserialize)]
pub(super) struct Visit {
    project_id: i64,
    kind: Kind,
    target_number: i64,
}

pub(super) async fn record(
    State(app): State<App>,
    headers: HeaderMap,
    Input(visit): Input<Visit>,
) -> WebResult<StatusCode> {
    let actor = identify_v4(&app.db, &headers).await?;
    save(&app, &actor, visit).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub(in crate::v4) async fn record_page(
    app: &App,
    actor: &str,
    project_id: i64,
    page: &str,
    type_id: &str,
) {
    if actor.is_empty() {
        return;
    }
    let kind = match page {
        "projects:wikis:show" => Kind::Wiki,
        "projects:work_items:show" => Kind::Issue,
        "projects:merge_requests:show" => Kind::Review,
        _ => return,
    };
    let Ok(target_number) = type_id.parse::<i64>() else {
        return;
    };
    // Keep an otherwise readable page available if history storage fails.
    let _ = save(
        app,
        actor,
        Visit {
            project_id,
            kind,
            target_number,
        },
    )
    .await;
}

async fn save(app: &App, actor: &str, visit: Visit) -> WebResult<()> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR UPDATE")
        .bind(actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let kind = visit.kind.name();
    let pid: Uuid = sqlx::query_scalar(
        "SELECT p.id FROM forge_projects p WHERE p.api_id=$1
      AND ($3<>'issue' OR forge_issues_available(p.id,$2))
      AND ($3<>'review' OR forge_merge_requests_available(p.id,$2))
      AND EXISTS (SELECT FROM forge_recent_item($2,p.id,$3,$4))",
    )
    .bind(visit.project_id)
    .bind(actor)
    .bind(kind)
    .bind(visit.target_number)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    sqlx::query("DELETE FROM recently_viewed_items x WHERE x.username=$1 AND x.kind=$2 AND NOT EXISTS
        (SELECT FROM recently_viewed_items y WHERE y.username=$1 AND y.kind=$2 AND y.viewed_at > now()-interval '7 days')")
        .bind(actor).bind(kind).execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("INSERT INTO recently_viewed_items(username,project_id,kind,target_number) VALUES($1,$2,$3,$4)
       ON CONFLICT(username,kind,project_id,target_number) DO UPDATE SET viewed_at=clock_timestamp()")
        .bind(actor).bind(pid).bind(kind).bind(visit.target_number).execute(&mut *tx).await.map_err(internal)?;
    sqlx::query("DELETE FROM recently_viewed_items WHERE username=$1 AND kind=$2 AND (project_id,target_number) IN
       (SELECT project_id,target_number FROM recently_viewed_items WHERE username=$1 AND kind=$2 ORDER BY viewed_at DESC,project_id,target_number OFFSET 100)")
        .bind(actor).bind(kind).execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(())
}

#[derive(Serialize, sqlx::FromRow)]
pub(in crate::v4) struct RecentItem {
    pub(in crate::v4) kind: Kind,
    pub(in crate::v4) viewed_at: DateTime<Utc>,
    pub(in crate::v4) title: String,
    pub(in crate::v4) project_path: String,
    pub(in crate::v4) suffix: String,
    #[serde(skip)]
    pub(in crate::v4) target_number: i64,
}

pub(in crate::v4) async fn items(app: &App, actor: &str) -> WebResult<Vec<RecentItem>> {
    let mut items: Vec<RecentItem> = sqlx::query_as("WITH recent AS (
            SELECT x.*,max(viewed_at) OVER(PARTITION BY kind) AS last_visit
            FROM recently_viewed_items x WHERE x.username=$1)
        SELECT r.kind,r.viewed_at,r.target_number,x.title,x.project_path,x.suffix
        FROM recent r JOIN LATERAL forge_recent_item($1,r.project_id,r.kind,r.target_number) x ON true
        WHERE r.last_visit>now()-interval '7 days'
            AND (r.kind<>'issue' OR forge_issues_available(r.project_id,$1))
            AND (r.kind<>'review' OR forge_merge_requests_available(r.project_id,$1))
        ORDER BY r.viewed_at DESC,r.kind,r.project_id,r.target_number LIMIT 10")
        .bind(actor).fetch_all(&app.db).await.map_err(internal)?;
    for item in items.iter_mut().filter(|i| matches!(i.kind, Kind::Wiki)) {
        if let Some(slug) = item.suffix.strip_prefix(WIKI) {
            item.suffix = article_suffix(app, slug)?;
        }
    }
    Ok(items)
}

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
) -> WebResult<Json<Vec<RecentItem>>> {
    let actor = identify_v4(&app.db, &headers).await?;
    items(&app, &actor).await.map(Json)
}
