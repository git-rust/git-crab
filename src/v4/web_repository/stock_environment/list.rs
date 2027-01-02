use super::{context, delete_path, encode_segment, path, project_path, timestamp, writer};
use crate::{
    App,
    access::{Permission, WebResult, internal},
    repository::Repo,
    v4::{
        Pagination, ci_visibility, deployments, environments::Environment, issues, pipeline_create,
        profiles, refs,
    },
};
use axum::{
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, HeaderValue, Uri},
    response::Response,
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};

#[derive(Deserialize)]
pub(super) struct Filters {
    scope: Option<String>,
    search: Option<String>,
    #[serde(default, deserialize_with = "crate::v4::optional_boolean")]
    nested: Option<bool>,
    #[serde(flatten)]
    pagination: Pagination,
}

#[derive(sqlx::FromRow)]
struct Row {
    #[sqlx(flatten)]
    environment: Environment,
    folder: Option<String>,
    folder_size: i64,
    has_action: bool,
}

#[derive(sqlx::FromRow)]
struct Deployment {
    id: i64,
    iid: i64,
    environment_id: i64,
    job_id: Option<i64>,
    job_name: Option<String>,
    pipeline_id: Option<i64>,
    can_retry_job: bool,
    actor_id: i64,
    actor: String,
    actor_name: String,
    #[sqlx(rename = "ref")]
    reference: String,
    sha: String,
    status: String,
    created_at: DateTime<Utc>,
    finished_at: Option<DateTime<Utc>>,
    tag: bool,
    tier_in_yaml: Option<String>,
}

#[derive(sqlx::FromRow)]
struct PipelineAction {
    pipeline_id: i64,
    id: i64,
    name: String,
    status: String,
    manual_job: bool,
    scheduled_at: Option<DateTime<Utc>>,
    outdated: bool,
}

impl Deployment {
    fn value(
        &self,
        app: &App,
        ctx: &issues::Context,
        commit: Option<&Value>,
        jobs_visible: bool,
        can_write_ref: bool,
        actions: &[PipelineAction],
    ) -> Value {
        let project_path = format!("/{}", project_path(ctx));
        let mut user = profiles::basic(app, self.actor_id, &self.actor);
        user["name"] = json!(self.actor_name);
        user["path"] = json!(format!("/{}", self.actor));
        let is_last = self.status == "success";
        let mut value = json!({
            "id": self.id, "iid": self.iid, "sha": self.sha,
            "ref": { "name": self.reference, "ref_path": format!("{project_path}/-/tree/{}", encode_segment(&self.reference)) },
            "status": self.status, "created_at": timestamp(self.created_at),
            "deployed_at": self.finished_at.map(timestamp), "tag": self.tag,
            "last?": is_last, "is_last": is_last, "tier_in_yaml": self.tier_in_yaml,
            "user": user, "commit": commit, "cluster": null,
            "web_path": format!("{}/{}/deployments/{}", path(ctx), self.environment_id, self.iid),
        });
        if jobs_visible && let Some(id) = self.job_id {
            value["deployable"] = json!({
                "id": id, "name": self.job_name, "build_path": format!("{project_path}/-/jobs/{id}"),
            });
            if can_write_ref && self.can_retry_job {
                value["deployable"]["retry_path"] =
                    json!(format!("{project_path}/-/jobs/{id}/retry"));
            }
        }
        if writer(ctx) && is_last {
            let mut manual = Vec::new();
            let mut scheduled = Vec::new();
            for action in actions
                .iter()
                .filter(|action| Some(action.name.as_str()) != self.job_name.as_deref())
            {
                let playable = can_write_ref
                    && !action.outdated
                    && matches!(action.status.as_str(), "manual" | "scheduled");
                let mut entity = json!({
                    "id": action.id, "name": action.name, "playable": playable,
                    "scheduled_at": action.scheduled_at.map(timestamp),
                });
                if playable {
                    entity["play_path"] =
                        json!(format!("{project_path}/-/jobs/{}/play", action.id));
                }
                if action.manual_job {
                    manual.push(entity);
                } else {
                    scheduled.push(entity);
                }
            }
            value["manual_actions"] = json!(self.job_id.map(|_| manual));
            value["scheduled_actions"] = json!(self.job_id.map(|_| scheduled));
        }
        value
    }
}

const MATCHING: &str = "
WITH matching AS (
    SELECT e.*, CASE WHEN strpos(name,'/')>0 THEN split_part(name,'/',1) END AS folder
    FROM ci_environments e
    WHERE project_id=$1
      AND ($2::text IS NULL OR (strpos(name,'/')>0 AND split_part(name,'/',1)=$2))
      AND ($3::text IS NULL OR starts_with(lower(name),lower($3))
        OR (strpos(name,'/')>0 AND starts_with(lower(ltrim(ltrim(name, split_part(name,'/',1)),'/')),lower($3))))
)";

pub(super) async fn index(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    Query(filters): Query<Filters>,
) -> WebResult<Response> {
    let ctx = context(&app, &headers, &format!("{owner}/{project}")).await?;
    response(&app, &ctx, &uri, filters, None).await
}

pub(super) async fn response(
    app: &App,
    ctx: &issues::Context,
    uri: &Uri,
    filters: Filters,
    folder: Option<&str>,
) -> WebResult<Response> {
    let nested = folder.is_none() && filters.nested.unwrap_or_default();
    let stopped = filters.scope.as_deref() == Some("stopped");
    let search = filters
        .search
        .as_deref()
        .filter(|term| term.chars().count() >= 3);
    let page = filters.pagination.validate()?;
    let mut tx = deployments::snapshot(app).await?;
    let (available, active, stopped_count, total): (i64, i64, i64, i64) = sqlx::query_as(&format!(
        "{MATCHING} SELECT count(*) FILTER(WHERE state='available'),
            count(*) FILTER(WHERE state<>'stopped'), count(*) FILTER(WHERE state='stopped'),
            CASE WHEN $4 THEN count(DISTINCT (folder,CASE WHEN folder IS NULL THEN id END))
                   FILTER (WHERE (state='stopped')=$5)
                 ELSE count(*) FILTER (WHERE (state='stopped')=$5) END
         FROM matching"
    ))
    .bind(ctx.project.id)
    .bind(folder)
    .bind(search)
    .bind(nested)
    .bind(stopped)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let grouped = if nested {
        "SELECT max(id) AS id, count(*) AS folder_size, coalesce(folder, name) AS label
         FROM matching WHERE (state='stopped')=$4
         GROUP BY folder, CASE WHEN folder IS NULL THEN id END,
            coalesce(folder,name) ORDER BY label, max(id) OFFSET $5 LIMIT $6"
    } else {
        "SELECT id, 1::bigint AS folder_size, name AS label
         FROM matching WHERE (state='stopped')=$4 ORDER BY name,id OFFSET $5 LIMIT $6"
    };
    let rows: Vec<Row> = sqlx::query_as(&format!(
        "{MATCHING}, selected AS ({grouped})
         SELECT e.*, selected.folder_size,
             e.state='available' AND EXISTS(SELECT FROM ci_environment_stop_jobs WHERE environment_id=e.id) AS has_action
         FROM selected JOIN matching e USING (id) ORDER BY selected.label,e.id"
    ))
    .bind(ctx.project.id).bind(folder).bind(search).bind(stopped)
    .bind(page.offset() as i64).bind(i64::from(page.size))
    .fetch_all(&mut *tx).await.map_err(internal)?;
    let ids = rows
        .iter()
        .map(|row| row.environment.id)
        .collect::<Vec<_>>();
    let deployments: Vec<Deployment> = sqlx::query_as(
        "SELECT d.*, u.api_id AS actor_id, coalesce(u.display_name,u.username) AS actor_name,
             j.name AS job_name, j.pipeline_id,
             coalesce(NOT j.retried AND j.status IN ('success','failed','canceled')
               AND NOT ci_job_has_outdated_deployment(j.id),false) AS can_retry_job,
             j.environment->>'deployment_tier' AS tier_in_yaml
         FROM unnest($1::bigint[]) AS e(id)
         JOIN LATERAL (
            (SELECT * FROM ci_deployment_details WHERE environment_id=e.id AND status='success'
             ORDER BY finished_at DESC NULLS LAST,id DESC LIMIT 1)
            UNION ALL
            (SELECT * FROM ci_deployment_details WHERE environment_id=e.id
             AND status IN ('running','blocked') ORDER BY id DESC LIMIT 1)
         ) d ON true
         JOIN accounts u ON u.username=d.actor
         LEFT JOIN ci_jobs j ON j.id=d.job_id",
    )
    .bind(ids)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let jobs_visible = ci_visibility::stored(&mut *tx, &ctx.project)
        .await?
        .is_none_or(|settings| {
            settings.permits(
                &ctx.project.visibility,
                ctx.project.direct_level.max(ctx.project.group_level),
            )
        });
    let write = writer(ctx)
        && sqlx::query_scalar::<_, bool>(
            "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
        )
        .bind(ctx.project.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let mut actions = HashMap::<i64, Vec<PipelineAction>>::new();
    if jobs_visible && write {
        let pipelines: Vec<_> = deployments
            .iter()
            .filter(|row| row.status == "success")
            .filter_map(|row| row.pipeline_id)
            .collect::<HashSet<_>>()
            .into_iter()
            .collect();
        let rows: Vec<PipelineAction> = sqlx::query_as(
            "SELECT pipeline_id,id,name,status,manual_job,scheduled_at,
                    ci_job_has_outdated_deployment(id) AS outdated
             FROM ci_jobs WHERE pipeline_id=ANY($1) AND NOT retried AND bridge_includes IS NULL
               AND ((manual_job AND status IN ('manual','success','failed','canceled','skipped'))
                  OR (delayed_seconds IS NOT NULL AND status IN ('scheduled','success','failed','canceled','skipped')))
             ORDER BY id",
        )
        .bind(&pipelines).fetch_all(&mut *tx).await.map_err(internal)?;
        for action in rows {
            actions.entry(action.pipeline_id).or_default().push(action);
        }
    }
    tx.commit().await.map_err(internal)?;
    let repo = if jobs_visible && write && deployments.iter().any(|row| row.pipeline_id.is_some()) {
        Some(Repo::authorized(
            app,
            ctx.actor.clone(),
            ctx.project.id,
            ctx.permission,
        )?)
    } else {
        None
    };
    let mut can_write = HashMap::new();
    let commits = commit_metadata(app, ctx, &deployments).await?;
    let mut latest = HashMap::new();
    let mut upcoming = HashMap::new();
    for row in deployments {
        let mut can_write_ref = false;
        if let Some(repo) = repo.as_ref().filter(|_| row.pipeline_id.is_some()) {
            let key = (row.reference.clone(), row.tag);
            can_write_ref = if let Some(&allowed) = can_write.get(&key) {
                allowed
            } else {
                let allowed =
                    pipeline_create::ref_allowed(repo, &row.reference, row.tag, ctx.permission)
                        .await?;
                can_write.insert(key, allowed);
                allowed
            };
        }
        let value = row.value(
            app,
            ctx,
            commits.get(&row.sha),
            jobs_visible,
            can_write_ref,
            row.pipeline_id
                .and_then(|id| actions.get(&id))
                .map(Vec::as_slice)
                .unwrap_or_default(),
        );
        if row.status == "success" {
            latest.insert(row.environment_id, value);
        } else {
            upcoming.insert(row.environment_id, value);
        }
    }
    let base = path(ctx);
    let environments = rows.into_iter().map(|row| {
        let env = row.environment;
        let row_path = format!("{base}/{}", env.id);
        let folder_name = row.folder.as_deref().unwrap_or(&env.name);
        let name_without_type = env.name.split_once('/').map_or(env.name.as_str(), |(_, suffix)| suffix);
        let mut value = json!({
            "id": env.id, "global_id": format!("gid://gitlab/Environment/{}", env.id),
            "name": env.name, "name_without_type": name_without_type, "environment_type": row.folder,
            "external_url": env.external_url, "state": env.state, "tier": env.tier,
            "last_deployment": latest.remove(&env.id), "has_stop_action": row.has_action,
            "rollout_status": null, "environment_path": row_path,
            "stop_path": format!("{row_path}/stop"), "delete_path": delete_path(ctx, env.id),
            "folder_path": format!("{base}/folders/{}", encode_segment(folder_name)),
            "created_at": timestamp(env.created_at), "updated_at": timestamp(env.updated_at),
            "can_stop": write && env.state == "available", "can_force_stop": write && env.state == "stopping",
            "can_delete": write && env.state == "stopped",
        });
        if let Some(deployment) = upcoming.remove(&env.id) {
            value["upcoming_deployment"] = deployment;
        }
        if write {
            value["cancel_auto_stop_path"] = json!(format!("{row_path}/cancel_auto_stop"));
        }
        if let Some(auto_stop) = env.auto_stop_at {
            value["auto_stop_at"] = json!(timestamp(auto_stop));
        }
        if nested {
            json!({"name": folder_name, "size": row.folder_size, "latest": value})
        } else {
            value
        }
    }).collect::<Vec<_>>();
    let mut body = json!({
        "environments": environments, "available_count": available, "active_count": active,
        "stopped_count": stopped_count,
    });
    if folder.is_none() {
        let can_setup = write && ctx.project.code_visible();
        let has_review_app: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM ci_environments WHERE project_id=$1 AND starts_with(name,'review/'))",
        )
        .bind(ctx.project.id).fetch_one(&app.db).await.map_err(internal)?;
        body["review_app"] =
            json!({"can_setup_review_app": can_setup, "has_review_app": has_review_app});
        if can_setup {
            body["review_app"]["all_clusters_empty"] = json!(true);
            body["review_app"]["review_snippet"] = json!(
                r#"{"deploy_review"=>{"stage"=>"deploy", "script"=>["echo \"Deploy a review app\""], "environment"=>{"name"=>"review/$CI_COMMIT_REF_NAME", "url"=>"https://$CI_ENVIRONMENT_SLUG.example.com"}, "only"=>["branches"]}}"#
            );
        }
        body["can_stop_stale_environments"] = json!(write);
    }
    let mut response = page.response_body(&app.origin, uri, &body, total as u64)?;
    if folder.is_none() {
        response
            .headers_mut()
            .insert("poll-interval", HeaderValue::from_static("3000"));
    }
    Ok(response)
}

async fn commit_metadata(
    app: &App,
    ctx: &issues::Context,
    deployments: &[Deployment],
) -> WebResult<HashMap<String, Value>> {
    if deployments.is_empty() || !ctx.project.code_visible() {
        return Ok(HashMap::new());
    }
    let project = project_path(ctx);
    let mut repo = Repo::authorized(app, ctx.actor.clone(), ctx.project.id, Permission::Read)?;
    repo.project_url = Some(app.origin.join(&project).map_err(internal)?);
    let ids: Vec<_> = deployments
        .iter()
        .map(|row| row.sha.clone())
        .collect::<HashSet<_>>()
        .into_iter()
        .collect();
    let mut metadata = match refs::commits(&repo, &ids).await {
        Ok(metadata) => metadata,
        Err(error) if error.0 == axum::http::StatusCode::NOT_FOUND => HashMap::new(),
        Err(error) => return Err(error),
    };
    for (sha, row) in &mut metadata {
        row["commit_path"] = json!(format!("/{project}/-/commit/{sha}"));
    }
    Ok(metadata)
}
