use super::{bad_request, issues, repository};
use crate::{
    App,
    access::{Permission, WebResult, internal},
    protection::{branches, tags},
    repository::Repo,
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, header},
    response::IntoResponse,
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Deserialize, Default, Copy, Clone, PartialEq, Eq, async_graphql::Enum)]
#[graphql(name = "PipelineScopeEnum")]
#[serde(rename_all = "lowercase")]
pub(super) enum Scope {
    #[default]
    All,
    Finished,
    Branches,
    Tags,
}

#[derive(Deserialize)]
pub(crate) struct Filters {
    #[serde(default)]
    scope: Scope,
    #[serde(rename = "ref")]
    reference: Option<String>,
    status: Option<String>,
    source: Option<String>,
    username: Option<String>,
    first: Option<u32>,
    last: Option<u32>,
    after: Option<i64>,
    before: Option<i64>,
    #[serde(default)]
    count_only: bool,
}

impl Filters {
    fn page(&self) -> WebResult<Page> {
        let size = self.first.or(self.last).unwrap_or(15);
        let backward = self.last.is_some() || self.before.is_some();
        if !(1..=20).contains(&size)
            || self.first.is_some() && self.last.is_some()
            || self.first.is_some() && self.before.is_some()
            || backward && self.after.is_some()
            || self.after.or(self.before).is_some_and(|id| id < 1)
        {
            return Err(bad_request("Invalid pipeline cursor or page size"));
        }
        Ok(Page {
            backward,
            size: size as usize,
            cursor: self.after.or(self.before),
        })
    }
}

impl Scope {
    pub(super) fn tag(self) -> Option<bool> {
        match self {
            Scope::Branches => Some(false),
            Scope::Tags => Some(true),
            _ => None,
        }
    }
}

struct Page {
    backward: bool,
    size: usize,
    cursor: Option<i64>,
}

#[derive(Serialize, Default)]
struct PageInfo {
    has_next_page: bool,
    has_previous_page: bool,
    start_cursor: Option<i64>,
    end_cursor: Option<i64>,
}

#[derive(sqlx::FromRow, Serialize)]
struct Stage {
    #[serde(skip)]
    pipeline_id: i64,
    name: String,
    statuses: Vec<String>,
}

#[derive(sqlx::FromRow, Serialize)]
struct Pipeline {
    id: i64,
    iid: i64,
    sha: String,
    branch: String,
    tag: bool,
    source: String,
    status: String,
    config_error: Option<String>,
    actor_id: i64,
    actor_name: String,
    #[sqlx(skip)]
    latest: bool,
    retryable: bool,
    cancelable: bool,
    has_manual_actions: bool,
    has_scheduled_actions: bool,
    #[serde(skip)]
    manual_bridge_ids: Vec<i64>,
    finished_at: Option<DateTime<Utc>>,
    duration: Option<i64>,
    #[sqlx(skip)]
    commit_title: Option<String>,
    #[sqlx(skip)]
    stages: Vec<Stage>,
    #[sqlx(skip)]
    can_manage: bool,
}

pub(super) const FILTER: &str = "FROM ci_pipelines c WHERE c.project_id=$1
    AND ($2::boolean IS NULL OR c.tag=$2)
    AND (NOT $3 OR c.status IN ('success','warning','failed','canceled','skipped'))
    AND ($4::text IS NULL OR c.branch=$4)
    AND ($5::text IS NULL OR c.status=$5)
    AND (($6::text IS NULL AND c.source<>'parent_pipeline') OR c.source=$6)
    AND ($7::text IS NULL OR c.actor=$7)";

pub(crate) async fn index(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(filters): Query<Filters>,
) -> WebResult<impl IntoResponse> {
    use serde_json::json;

    let (project, repo) = repository(&app, &headers, &id).await?;
    let page = filters.page()?;
    let status = filters.status.as_deref().map(str::to_ascii_lowercase);
    let finished = matches!(filters.scope, Scope::Finished);
    let mut tx = issues::snapshot(&app.db).await?;
    let cache_header = [(header::CACHE_CONTROL, "no-store")];
    if filters.count_only {
        let count: i64 = sqlx::query_scalar(&format!(
            "SELECT count(*) FROM (SELECT c.id {FILTER} LIMIT 1001) counted"
        ))
        .bind(project.id)
        .bind(filters.scope.tag())
        .bind(finished)
        .bind(&filters.reference)
        .bind(&status)
        .bind(&filters.source)
        .bind(&filters.username)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        tx.commit().await.map_err(internal)?;
        return Ok((cache_header, Json(json!({"count": count}))));
    }
    let (comparison, order) = if page.backward {
        (">", "ASC")
    } else {
        ("<", "DESC")
    };
    let mut rows: Vec<Pipeline> = sqlx::query_as(&format!(
        "WITH page AS (
            SELECT c.* {FILTER} AND ($8::bigint IS NULL OR c.id{comparison}$8)
            ORDER BY c.id {order} LIMIT $9
         )
         SELECT c.id,c.iid,c.sha,c.branch,c.tag,c.source,c.status,c.config_error,
            a.api_id AS actor_id,coalesce(a.display_name,a.username) AS actor_name,
            jobs.retryable,jobs.has_manual_actions,jobs.has_scheduled_actions,jobs.manual_bridge_ids,
            c.status IN ('pending','running','manual','scheduled') AS cancelable,
            CASE WHEN c.status IN ('success','warning','failed','canceled','skipped')
              THEN coalesce(jobs.finished_at,c.updated_at) END AS finished_at,
            CASE WHEN jobs.finished_at IS NOT NULL AND jobs.started_at IS NOT NULL THEN
                GREATEST(0,EXTRACT(epoch FROM (jobs.finished_at-jobs.started_at))::bigint) END AS duration
         FROM page c JOIN accounts a ON a.username=c.actor
         CROSS JOIN LATERAL (
            SELECT coalesce(bool_or(status IN ('failed','canceled','canceling')),false) AS retryable,
                coalesce(bool_or(status='manual' AND downstream_pipeline_id IS NULL
                    AND jsonb_typeof(bridge_includes) IS DISTINCT FROM 'object'),false) AS has_manual_actions,
                coalesce(bool_or(status='scheduled'),false) AS has_scheduled_actions,
                coalesce(array_agg(id ORDER BY id) FILTER (WHERE status='manual' AND downstream_pipeline_id IS NULL
                    AND jsonb_typeof(bridge_includes)='object'),ARRAY[]::bigint[]) AS manual_bridge_ids,
                min(started_at) AS started_at,max(finished_at) AS finished_at
            FROM ci_jobs WHERE pipeline_id=c.id AND NOT retried
         ) jobs ORDER BY c.id {order}"
    ))
    .bind(project.id)
    .bind(filters.scope.tag())
    .bind(finished)
    .bind(&filters.reference)
    .bind(&status)
    .bind(&filters.source)
    .bind(&filters.username)
    .bind(page.cursor)
    .bind((page.size + 1) as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let more = rows.len() > page.size;
    rows.truncate(page.size);
    if page.backward {
        rows.reverse();
    }
    let ids: Vec<i64> = rows.iter().map(|row| row.id).collect();
    let mut grouped = BTreeMap::<i64, Vec<Stage>>::new();
    if !ids.is_empty() {
        let stages: Vec<Stage> = sqlx::query_as(
            "SELECT pipeline_id,stage AS name,array_agg(DISTINCT CASE
               WHEN status='failed' AND allow_failure THEN 'warning' ELSE status END) AS statuses
             FROM ci_commit_statuses WHERE pipeline_id=ANY($1) AND NOT retried
             GROUP BY pipeline_id,stage,stage_index ORDER BY pipeline_id,stage_index,stage",
        )
        .bind(&ids)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
        for stage in stages {
            grouped.entry(stage.pipeline_id).or_default().push(stage);
        }
    }
    let writable = repo.permission >= Permission::Write
        && sqlx::query_scalar::<_, bool>(
            "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
        )
        .bind(project.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;

    let (titles, tips) = tokio::try_join!(commit_titles(&repo, &rows), ref_tips(&repo, &rows))?;
    for row in &mut rows {
        row.commit_title = titles.get(&row.sha).cloned();
        row.latest = tips.get(&full_ref(row)).is_some_and(|sha| sha == &row.sha);
        row.stages = grouped.remove(&row.id).unwrap_or_default();
    }
    if writable && !rows.is_empty() {
        let path = repo.path.clone();
        let permission = repo.permission;
        rows = tokio::task::spawn_blocking(move || {
            let mut rows = rows;
            let branches = branches::Policy::load(&path)?;
            let tags = tags::Policy::load(&path)?;
            for row in &mut rows {
                let name = row.branch.as_bytes();
                row.can_manage = if row.tag {
                    tags.can_create(name, permission.level())
                } else {
                    branches.can_push(name, permission.level())
                        || branches.can_merge(name, permission)
                };
            }
            anyhow::Ok(rows)
        })
        .await
        .map_err(internal)?
        .map_err(internal)?;
    }
    let needs_bridge_access = |row: &Pipeline| {
        row.can_manage && !row.has_manual_actions && !row.manual_bridge_ids.is_empty()
    };
    if rows.iter().any(needs_bridge_access) {
        let mut connection = app.db.acquire().await.map_err(internal)?;
        for row in &mut rows {
            if !needs_bridge_access(row) {
                continue;
            }
            for job in &row.manual_bridge_ids {
                if crate::ci::children::manual_bridge_can_play(
                    &app,
                    &mut connection,
                    project.id,
                    row.id,
                    *job,
                    &repo.actor,
                )
                .await?
                {
                    row.has_manual_actions = true;
                    break;
                }
            }
        }
    }
    let info = PageInfo {
        has_next_page: if page.backward {
            page.cursor.is_some()
        } else {
            more
        },
        has_previous_page: if page.backward {
            more
        } else {
            page.cursor.is_some()
        },
        start_cursor: rows.first().map(|row| row.id),
        end_cursor: rows.last().map(|row| row.id),
    };
    Ok((
        cache_header,
        Json(json!({"pipelines": rows, "page_info": info})),
    ))
}

fn full_ref(pipeline: &Pipeline) -> String {
    let kind = if pipeline.tag { "tags" } else { "heads" };
    format!("refs/{kind}/{}", pipeline.branch)
}

async fn ref_tips(repo: &Repo, rows: &[Pipeline]) -> WebResult<BTreeMap<String, String>> {
    let refs: BTreeSet<String> = rows.iter().map(full_ref).collect();
    if refs.is_empty() {
        return Ok(BTreeMap::new());
    }
    let mut args = vec![
        "for-each-ref",
        "--format=%(refname)%00%(objectname)%00%(*objectname)",
        "--",
    ];
    args.extend(refs.iter().map(String::as_str));
    let output = repo.read(&args, 256 * 1024).await?;
    Ok(String::from_utf8_lossy(&output)
        .lines()
        .filter_map(|line| {
            let (name, values) = line.split_once('\0')?;
            let (id, target) = values.split_once('\0')?;
            refs.contains(name).then(|| {
                (
                    name.to_owned(),
                    if target.is_empty() { id } else { target }.to_owned(),
                )
            })
        })
        .collect())
}

async fn commit_titles(repo: &Repo, rows: &[Pipeline]) -> WebResult<BTreeMap<String, String>> {
    if rows.is_empty() {
        return Ok(BTreeMap::new());
    }
    let mut args = vec![
        "show",
        "--no-patch",
        "--no-walk=unsorted",
        "--format=%H%x00%s",
    ];
    args.extend(
        rows.iter()
            .map(|row| row.sha.as_str())
            .collect::<BTreeSet<_>>(),
    );
    args.push("--");
    let Some(output) = repo.output(&args, 256 * 1024).await? else {
        return Ok(BTreeMap::new());
    };
    Ok(String::from_utf8_lossy(&output)
        .lines()
        .filter_map(|line| line.split_once('\0'))
        .map(|(sha, title)| (sha.to_owned(), title.to_owned()))
        .collect())
}

pub(crate) async fn configuration(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<impl IntoResponse> {
    let (project, repo) = repository(&app, &headers, &id).await?;
    let (has_ci, can_clear_cache) = configuration_for(&app, &project, &repo).await?;
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Json(serde_json::json!({"has_ci":has_ci,"can_clear_cache":can_clear_cache})),
    ))
}

pub(super) async fn configuration_for(
    app: &App,
    project: &super::Project,
    repo: &Repo,
) -> WebResult<(bool, bool)> {
    let default = format!("refs/heads/{}", project.default_branch);
    let matches = repo
        .output(&["ls-tree", "-z", &default, "--", ".gitlab-ci.yml"], 4096)
        .await?;
    let can_clear_cache = if repo.permission >= Permission::Write {
        let mut db = app.db.acquire().await.map_err(internal)?;
        super::lifecycle::is_writable(&mut db, project.id).await?
    } else {
        false
    };
    let has_ci = matches
        .is_some_and(|data| data.starts_with(b"100644 blob ") || data.starts_with(b"100755 blob "));
    Ok((has_ci, can_clear_cache))
}

pub(super) async fn clear_runner_cache(app: &App, headers: &HeaderMap, id: &str) -> WebResult<()> {
    let (project, repo, credential) = super::refs::write::writable(app, headers, id).await?;
    let (mut tx, _) =
        crate::push_access::lease(&app.db, project.id, &repo.actor, repo.permission).await?;
    crate::access::lock_token(&mut tx, &repo.actor, &credential).await?;
    sqlx::query(
        "UPDATE forge_projects SET jobs_cache_index=coalesce(jobs_cache_index,0)+1 WHERE id=$1",
    )
    .bind(project.id)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(())
}

pub(crate) async fn clear_cache_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
) -> WebResult<axum::http::StatusCode> {
    clear_runner_cache(&app, &headers, &format!("{owner}/{project}")).await?;
    Ok(axum::http::StatusCode::OK)
}
