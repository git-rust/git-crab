use super::{Project, bad_request};
use crate::{
    App,
    access::{Permission, WebResult, identify_v4, internal, missing},
    repository::Repo,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use futures_util::{StreamExt, stream};
use serde_json::{Value, json};
use std::collections::HashMap;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/starrers", get(starrers))
        .route("/projects/{id}/statistics", get(fetch_statistics))
        .route("/projects/{id}/star", post(star).layer(Extension(true)))
        .route("/projects/{id}/unstar", post(star).layer(Extension(false)))
}

pub(super) fn topics(input: Vec<String>) -> WebResult<Vec<String>> {
    let mut result = Vec::new();
    for topic in input {
        let name = topic.trim();
        if name.is_empty() {
            continue;
        }
        if name.chars().any(char::is_control) || name.chars().count() > 255 {
            return Err(bad_request("Invalid project topic"));
        }
        result.push(name.to_owned());
    }
    result.sort();
    result.dedup();
    if result.len() > 128 {
        return Err(bad_request("Too many project topics"));
    }
    Ok(result)
}

#[derive(sqlx::FromRow)]
struct Meta {
    description: Option<String>,
    group_notification_source_level: Option<i32>,
    group_notification_level: Option<String>,
    issues_access_level: super::ci_visibility::Level,
    open_issues_count: Option<i64>,
    wiki_level: super::wiki::Level,
    pages_access_level: crate::package_policy::Level,
    snippets_level: super::wiki::Level,
    archived: bool,
    deletion_date: Option<chrono::NaiveDate>,
    lfs_enabled: bool,
    packages_enabled: bool,
    package_registry_level: crate::package_policy::Level,
    container_expiration_policy: Option<Value>,
    project_notification_level: String,
    container_registry_access_level: super::ci_visibility::Level,
    pipeline_variable_role: crate::ci::OverrideRole,
    ci_allow_fork_pipelines_to_run_in_parent_project: bool,
    ci_forward_deployment_enabled: bool,
    ci_forward_deployment_rollback_allowed: bool,
    build_timeout: Option<i32>,
    ci_separated_caches: bool,
    keep_latest_artifact: bool,
    public_jobs: Option<bool>,
    builds_access_level: Option<super::ci_visibility::Level>,
    merge_requests_access_level: Option<super::ci_visibility::Level>,
    repository_access_level: Option<super::ci_visibility::Level>,
    releases_access_level: super::ci_visibility::Level,
    id: Uuid,
    topics: Vec<String>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    last_activity_at: DateTime<Utc>,
    star_count: i64,
    forks_count: i64,
}

// Match CE's NotificationSetting.levels for the membership source.
fn notification_level(level: &str) -> Value {
    match level {
        "disabled" => json!(0),
        "participating" => json!(1),
        "watch" => json!(2),
        "global" => json!(3),
        "mention" => json!(4),
        "custom" => json!(5),
        _ => Value::Null,
    }
}

impl Meta {
    fn add(self, value: &mut Value) {
        value["description"] = json!(self.description);
        value["topics"] = json!(self.topics);
        value["tag_list"] = json!(self.topics);
        value["created_at"] = json!(self.created_at);
        value["last_activity_at"] = json!(self.last_activity_at);
        value["star_count"] = json!(self.star_count);
        value["forks_count"] = json!(self.forks_count);
        value["avatar_url"] = Value::Null;
    }
}

fn readme_rank(name: &str) -> Option<u8> {
    let name = name.to_ascii_lowercase();
    let (stem, suffix) = name.split_once('.').unwrap_or((&name, ""));
    if !matches!(stem, "readme" | "index" | "_index") {
        return None;
    }
    match suffix {
        "mdown" | "mkd" | "mkdn" | "md" | "markdown" | "rmd" | "adoc" | "ad" | "asciidoc"
        | "org" | "textile" | "rdoc" | "creole" | "wiki" | "mediawiki" | "rst" => Some(0),
        "" | "txt" => Some(1),
        _ => None,
    }
}

pub(super) fn plain_readme(path: &str) -> bool {
    readme_rank(path.rsplit('/').next().unwrap_or_default()) == Some(1)
}

async fn readme(app: &App, p: &Project, viewer: &str) -> WebResult<Option<String>> {
    let repo = Repo::authorized(app, viewer.to_owned(), p.id, Permission::Read)?;
    let Some(raw) = repo
        .output(
            &[
                "rev-parse",
                "--verify",
                "--quiet",
                &format!("refs/heads/{}^{{commit}}", p.default_branch),
            ],
            128,
        )
        .await?
    else {
        return Ok(None);
    };
    let sha = std::str::from_utf8(&raw).map_err(internal)?.trim();
    let files = crate::repository::tree_entries(&repo, sha, "", false).await?;
    let name = files
        .iter()
        .filter(|e| e.kind == "blob" && e.mode.starts_with("100"))
        .filter_map(|e| readme_rank(&e.name).map(|rank| (rank, &e.name)))
        .min();
    if let Some((_, name)) = name {
        let mut url = app
            .origin
            .join(&format!("{}/{}", p.owner, p.name))
            .map_err(internal)?;
        url.path_segments_mut()
            .map_err(|_| internal("invalid web origin"))?
            .extend(["-", "blob", &p.default_branch, name]);
        Ok(Some(url.into()))
    } else {
        Ok(None)
    }
}

pub(super) async fn page(
    app: &App,
    viewer: &str,
    projects: &[Project],
    simple: bool,
) -> WebResult<Vec<Value>> {
    let ids: Vec<_> = projects.iter().map(|p| p.id).collect();
    let metadata:Vec<Meta>=sqlx::query_as("SELECT p.id,p.wiki_access_level AS wiki_level,p.pages_access_level,p.snippets_access_level AS snippets_level,p.archived,(p.deletion_marked_at AT TIME ZONE 'UTC')::date deletion_date,p.topics,p.pipeline_variable_role,p.build_timeout,p.ci_separated_caches,p.public_jobs,p.builds_access_level,p.merge_requests_access_level,p.repository_access_level,p.releases_access_level,p.packages_enabled,p.package_registry_level,p.created_at,p.updated_at,p.last_activity_at,
        p.issues_access_level,coalesce(p.lfs_enabled,n.lfs_enabled) AS lfs_enabled,
        CASE WHEN $2<>'' THEN forge_project_open_issues_count(p.id,$2) END AS open_issues_count,
        CASE WHEN NOT p.description_is_null THEN p.description END AS description,
        group_preference.access_level AS group_notification_source_level,
        group_preference.level AS group_notification_level,
        coalesce(notifications.level,'global') AS project_notification_level,
        (SELECT count(*) FROM project_stars s WHERE s.project_id=p.id) AS star_count,
        (SELECT count(*) FROM project_forks f JOIN forge_readable_projects($2) child ON child.id=f.project_id
         WHERE f.parent_id=p.id) AS forks_count,
        p.container_registry_access_level,p.ci_allow_fork_pipelines_to_run_in_parent_project,
        p.ci_forward_deployment_enabled,p.ci_forward_deployment_rollback_allowed,
        p.keep_latest_artifact AND (SELECT keep_latest_artifact FROM ci_artifact_settings WHERE singleton) AS keep_latest_artifact,
        coalesce(reg.settings || jsonb_build_object('next_run_at',reg.next_run_at), receipt.container_expiration_policy) AS container_expiration_policy
        FROM projects p JOIN namespaces n ON n.id=p.namespace_id
        LEFT JOIN LATERAL (
            SELECT gm.access_level,coalesce(pref.level,'global') AS level
            FROM group_members gm LEFT JOIN account_scoped_notification_settings pref
              ON pref.username=gm.username AND pref.namespace_id=gm.namespace_id AND pref.project_id IS NULL
            WHERE NOT $3 AND $2<>'' AND n.kind='group' AND gm.username=$2
              AND gm.namespace_id=ANY(n.traversal_ids) AND forge_membership_active(gm.expires_at)
            -- CE selects one strongest grant. Break ties like the members API.
            ORDER BY gm.access_level DESC,(gm.namespace_id=n.id) DESC,
                     gm.expires_at DESC NULLS FIRST,gm.created_at,gm.namespace_id
            LIMIT 1
        ) group_preference ON true
        LEFT JOIN account_scoped_notification_settings notifications ON notifications.username=$2
            AND notifications.project_id=p.id AND notifications.namespace_id IS NULL
        LEFT JOIN gitlab_project_policy_imports receipt ON receipt.target_project=p.id
        LEFT JOIN container_registry_expiration_policies reg ON reg.project_id=p.id
        WHERE p.id=ANY($1)")
        .bind(&ids).bind(viewer).bind(simple).fetch_all(&app.db).await.map_err(internal)?;
    let mut by_id: HashMap<_, _> = metadata.into_iter().map(|m| (m.id, m)).collect();
    let mut shares = if simple || ids.is_empty() {
        HashMap::new()
    } else {
        super::project_shares::visible(app, viewer, &ids).await?
    };
    let mut rows = Vec::with_capacity(projects.len());
    let mut guests = Vec::new();
    for p in projects {
        let mut row = p.json(app);
        let meta = by_id.remove(&p.id).ok_or_else(missing)?;
        if !simple {
            if p.code_visible() {
                let repo = Repo::authorized(app, viewer.to_owned(), p.id, Permission::Read)?;
                let empty = !repo.has_visible_refs().await?;
                row["empty_repo"] = json!(empty);
                if empty {
                    row["readme_url"] = Value::Null;
                }
            }
            row["shared_with_groups"] = shares.remove(&p.id).unwrap_or_else(|| json!([]));
            row["lfs_enabled"] = json!(meta.lfs_enabled);
            row["archived"] = json!(meta.archived);
            row["marked_for_deletion_at"] = json!(meta.deletion_date);
            row["marked_for_deletion_on"] = json!(meta.deletion_date);
            row["wiki_enabled"] = json!(meta.wiki_level != super::wiki::Level::Disabled);
            row["wiki_access_level"] = json!(meta.wiki_level);
            row["pages_access_level"] = json!(meta.pages_access_level);
            if !viewer.is_empty() {
                // Project and fork initialization pin SHA-1, and repository imports require it.
                row["repository_object_format"] = json!("sha1");
                row["updated_at"] = Value::String(
                    meta.updated_at
                        .to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                );
                row["issues_access_level"] = json!(meta.issues_access_level);
                row["issues_enabled"] = json!(meta.open_issues_count.is_some());
                if let Some(count) = meta.open_issues_count {
                    row["open_issues_count"] = json!(count);
                }
            }
            row["snippets_enabled"] = json!(meta.snippets_level != super::wiki::Level::Disabled);
            row["snippets_access_level"] = json!(meta.snippets_level);
            if !viewer.is_empty() {
                row["releases_access_level"] = json!(meta.releases_access_level);
                // A shared grant may not have a matching namespace membership.
                if let Some(level) = meta.group_notification_level.as_deref()
                    && p.group_level.is_some()
                    && p.group_level == meta.group_notification_source_level
                {
                    row["permissions"]["group_access"]["notification_level"] =
                        notification_level(level);
                }
                if p.direct_level.is_some() {
                    row["permissions"]["project_access"]["notification_level"] =
                        notification_level(&meta.project_notification_level);
                }
            }
            if !viewer.is_empty()
                && let Some(level) = meta.repository_access_level
            {
                row["repository_access_level"] = json!(level);
                if level == super::ci_visibility::Level::Enabled
                    && !p.code_visible()
                    && p.visibility == "private"
                    && p.direct_level.max(p.group_level) == Some(10)
                {
                    guests.push((rows.len(), p.id));
                }
            }
            if !viewer.is_empty()
                && let Some((public_jobs, builds_access_level)) =
                    meta.public_jobs.zip(meta.builds_access_level)
            {
                row["public_jobs"] = json!(public_jobs);
                row["builds_access_level"] = json!(builds_access_level);
                // Feature availability is distinct from permission to read individual jobs.
                let jobs_enabled = match builds_access_level {
                    super::ci_visibility::Level::Disabled => false,
                    super::ci_visibility::Level::Private => p
                        .direct_level
                        .max(p.group_level)
                        .is_some_and(|level| level >= 10),
                    super::ci_visibility::Level::Enabled => true,
                };
                row["jobs_enabled"] = json!(jobs_enabled);
            }
            if !viewer.is_empty() {
                let api = format!("{}api/v4/projects/{}", app.origin, p.api_id);
                // Only advertise project routes served by this REST API.
                let mut links = json!({
                    "self": api,
                    "repo_branches": format!("{api}/repository/branches"),
                    "labels": format!("{api}/labels"),
                    "events": format!("{api}/events"),
                    "members": format!("{api}/members"),
                });
                if meta.open_issues_count.is_some() {
                    links["issues"] = json!(format!("{api}/issues"));
                }
                if let Some(level) = meta.merge_requests_access_level {
                    let enabled = super::merge_request_access::permits(
                        level,
                        p.direct_level.max(p.group_level),
                    );
                    row["merge_requests_access_level"] = json!(level);
                    row["merge_requests_enabled"] = json!(enabled);
                    if enabled {
                        links["merge_requests"] = json!(format!("{api}/merge_requests"));
                    }
                }
                row["_links"] = links;
            }
        }
        if !simple && matches!(p.role.as_str(), "owner" | "maintainer") {
            row["ci_allow_fork_pipelines_to_run_in_parent_project"] =
                json!(meta.ci_allow_fork_pipelines_to_run_in_parent_project);
            row["ci_forward_deployment_enabled"] = json!(meta.ci_forward_deployment_enabled);
            row["ci_forward_deployment_rollback_allowed"] =
                json!(meta.ci_forward_deployment_rollback_allowed);
            row["ci_pipeline_variables_minimum_override_role"] = json!(meta.pipeline_variable_role);
            row["build_timeout"] =
                json!(meta.build_timeout.unwrap_or(crate::ci::DEFAULT_JOB_TIMEOUT));
            row["ci_separated_caches"] = json!(meta.ci_separated_caches);
            row["keep_latest_artifact"] = json!(meta.keep_latest_artifact);
        }
        if !simple && !viewer.is_empty() {
            row["packages_enabled"] = json!(meta.packages_enabled);
            row["package_registry_access_level"] = json!(meta.package_registry_level);
            if let Some(policy) = &meta.container_expiration_policy {
                row["container_expiration_policy"] = policy.clone();
            } else if app.registry_signer.is_some() {
                row["container_expiration_policy"] =
                    super::registry_repositories::cleanup::default_policy(meta.created_at);
            }
            if app.registry_signer.is_some() {
                row["container_registry_access_level"] =
                    json!(meta.container_registry_access_level);
            }
        }
        meta.add(&mut row);
        if simple {
            let object = row.as_object_mut().expect("project is an object");
            for extra in [
                "merge_method",
                "squash_option",
                "only_allow_merge_if_all_discussions_are_resolved",
                "permissions",
            ] {
                object.remove(extra);
            }
            if p.code_visible() {
                row["readme_url"] = json!(readme(app, p, viewer).await?);
            }
        }
        rows.push(row);
    }
    if guests.is_empty() {
        return Ok(rows);
    }
    // Limit a page to four concurrent probes. Each still takes its own transfer
    // permit, and a failed probe omits only the marker on its row.
    let width = app.transfers.available_permits().clamp(1, 4);
    let mut probes = stream::iter(guests)
        .map(|(index, id)| async move { (index, Repo::guest_empty_repo(app, id).await) })
        .buffered(width);
    while let Some((index, empty)) = probes.next().await {
        if let Some(empty) = empty {
            rows[index]["empty_repo"] = json!(empty);
        }
    }
    Ok(rows)
}

pub(super) async fn full(app: &App, viewer: &str, project: &Project) -> WebResult<Value> {
    let mut rows = page(app, viewer, std::slice::from_ref(project), false).await?;
    rows.pop().ok_or_else(missing)
}

async fn star(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Extension(add): Extension<bool>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let p = super::find_from(&app, &actor, &id, super::READABLE_PROJECTS).await?;
    if !set_star(&app, &actor, p.id, add).await? {
        return Ok(StatusCode::NOT_MODIFIED.into_response());
    }
    Ok((StatusCode::CREATED, Json(full(&app, &actor, &p).await?)).into_response())
}

pub(super) async fn set_star(app: &App, actor: &str, project: Uuid, add: bool) -> WebResult<bool> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    super::groups::lock(&mut tx).await?;
    let accessible: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT FROM forge_readable_projects($1) WHERE id=$2)")
            .bind(actor)
            .bind(project)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    if !accessible {
        return Err(missing());
    }
    let query = if add {
        "INSERT INTO project_stars(project_id,username) VALUES($1,$2) ON CONFLICT DO NOTHING"
    } else {
        "DELETE FROM project_stars WHERE project_id=$1 AND username=$2"
    };
    let updated = sqlx::query(query)
        .bind(project)
        .bind(actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?
        .rows_affected();
    tx.commit().await.map_err(internal)?;
    Ok(updated != 0)
}

#[derive(serde::Deserialize)]
struct StarQuery {
    #[serde(flatten)]
    pagination: super::Pagination,
    search: Option<String>,
}

async fn starrers(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<StarQuery>,
) -> WebResult<Response> {
    let viewer = super::viewer(&app, &headers).await?;
    let page = q.pagination.validate()?;
    let mut tx = super::issues::snapshot(&app.db).await?;
    let project =
        super::find_from_connection(&mut *tx, &viewer, &id, super::VISIBLE_PROJECTS).await?;
    const FILTER: &str = "FROM project_stars s JOIN accounts u USING(username)
        WHERE s.project_id=$1 AND NOT u.blocked
        AND (u.username=$2 OR NOT coalesce((u.profile_details->>'private_profile')::boolean,false))
        AND (strpos(lower(u.username),lower($3))>0 OR strpos(lower(u.display_name),lower($3))>0)";
    let search = q.search.as_deref().unwrap_or_default();
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {FILTER}"))
        .bind(project.id)
        .bind(&viewer)
        .bind(search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    type Star = (i64, String, String, Option<DateTime<Utc>>);
    let stars: Vec<Star> = sqlx::query_as(&format!(
        "SELECT u.api_id,u.username,coalesce(u.display_name,u.username),s.starred_since {FILTER}
        ORDER BY s.starred_since DESC NULLS LAST,u.api_id LIMIT $4 OFFSET $5"
    ))
    .bind(project.id)
    .bind(&viewer)
    .bind(search)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let rows = stars
        .into_iter()
        .map(|(id, username, name, since)| {
            let mut user = super::profiles::basic(&app, id, &username);
            user["name"] = json!(name);
            json!({"user":user,"starred_since":since})
        })
        .collect();
    page.response(&app.origin, &uri, rows, total as u64)
}

async fn fetch_statistics(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Json<Value>> {
    let (project, _repo) = super::repository(&app, &headers, &id).await?;
    let days: Vec<(chrono::NaiveDate, i64)> = sqlx::query_as(
        "SELECT day,fetches FROM project_daily_fetches WHERE project_id=$1
         AND day BETWEEN (now() AT TIME ZONE 'UTC')::date-29 AND (now() AT TIME ZONE 'UTC')::date
         ORDER BY day DESC",
    )
    .bind(project.id)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let total: i64 = days.iter().map(|(_, n)| n).sum();
    let rows = days
        .into_iter()
        .map(|(date, count)| json!({"date":date,"count":count}))
        .collect::<Vec<_>>();
    Ok(Json(json!({"fetches":{"total":total,"days":rows}})))
}
